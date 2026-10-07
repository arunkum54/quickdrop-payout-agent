"""The dispute agent. One pass per rider message:

  message -> (dedupe, per-rider lock) -> understand (LLM or rules; safety flags always from rules)
          -> investigate with tools (trips, payouts, PaySwift ledger, policy)   <- CODE decides what is owed
          -> decide per dispute: auto-pay / approval / escalate / explain         <- CODE decides money + routing
          -> execute payouts idempotently -> render reply from verified facts      <- LLM may only polish wording
Everything is written to the trace as it happens.
"""
import logging, time
from datetime import datetime, date
from . import config, db, llm, locks, nlu, ops, payments, policy, replies

log = logging.getLogger("qd.agent")
IST = db.IST
FAMILY = {"incentive": "incentive", "penalty": "penalty"}


class Busy(Exception):
    pass


def parse_received(s):
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=IST)
    except Exception:
        return datetime.now(IST)


def _family(item):
    return item["kind"] if item["kind"] in ("incentive", "penalty") else "trip"


def _trip_facts(t, lines):
    return {"trip_id": t["trip_id"], "day": t["ist_day"], "status": t["status"], "km": float(t["distance_km"]),
            "surge": float(t["surge"]), "expected": policy.expected_for_trip(t), "paid": policy._paid(lines, t["trip_id"])}


# ---------------------------------------------------------------- entry point
def handle(msg: dict) -> str:
    rider = db.norm_rider(msg["rider_id"])
    mid, text = str(msg["message_id"]), (msg.get("text") or "").strip()
    received = parse_received(msg.get("received_at"))
    inserted = db.q1("INSERT INTO messages(message_id,rider_id,text,received_at) VALUES (%s,%s,%s,%s) "
                     "ON CONFLICT DO NOTHING RETURNING message_id", (mid, rider, text, received))
    if inserted:
        db.trace(rider, "message_in", "whatsapp_message", {"message_id": mid, "text": text, "received_at": msg.get("received_at")}, None, mid)
    lock = locks.rider_lock(rider)
    if not lock.acquire(timeout=9):
        raise Busy()
    try:
        row = db.q1("SELECT reply FROM messages WHERE message_id=%s", (mid,))
        if row and row["reply"] is not None:          # vendor redelivery: same answer, no second side effect
            db.trace(rider, "decision", "duplicate_delivery_ignored", {"message_id": mid}, {"reply": row["reply"]}, mid)
            return row["reply"]
        try:
            reply = _process(rider, mid, text, received)
        except Exception as e:
            log.exception("agent failure")
            db.trace(rider, "error", "agent_exception", {"message_id": mid}, {"error": repr(e)}, mid)
            ops.create_item(rider, "escalation", None, "Agent error while handling message %s: %r" % (mid, e), dedupe_key="err:" + mid, message_id=mid)
            reply = replies._t(nlu.detect_lang(text), "Thodi technical dikkat aa gayi. Maine aapki baat ops team ko bhej di hai, wo jaldi sampark karenge.",
                               "We hit a technical problem. I've passed your message to the ops team and they'll get back to you.")
        db.q("UPDATE messages SET reply=%s, done_at=now() WHERE message_id=%s", (reply, mid))
        db.trace(rider, "reply", "reply_to_rider", None, reply, mid)
        return reply
    finally:
        lock.release()


# ---------------------------------------------------------------- context (memory)
def _load_ctx(rider, received):
    row = db.q1("SELECT state, updated_at FROM context WHERE rider_id=%s", (rider,))
    if not row:
        return {}
    at = row["state"].get("at")
    if at and abs((received - parse_received(at)).total_seconds()) > 24 * 3600:
        return {}
    return row["state"]


def _save_ctx(rider, state):
    db.q("INSERT INTO context(rider_id,state) VALUES (%s,%s) ON CONFLICT (rider_id) DO UPDATE SET state=EXCLUDED.state, updated_at=now()",
         (rider, db.J(state)))


def _history(rider, exclude_mid):
    rows = db.q("SELECT text, reply FROM messages WHERE rider_id=%s AND message_id<>%s AND reply IS NOT NULL ORDER BY created_at DESC LIMIT 4", (rider, exclude_mid))
    h = []
    for r in reversed(rows):
        h += [{"who": "rider", "text": r["text"]}, {"who": "agent", "text": r["reply"]}]
    return h


# ---------------------------------------------------------------- investigation (tools)
def _investigate(rider, u, today, trips, lines, known, ctx):
    res = {"owed": [], "no_issue": [], "oow": [], "bad_trip": [], "unverifiable": [], "extenuating": [], "needs_info": False, "vague_kind": None, "claimed_count": None}
    seen = set()

    def add_owed(it):
        if it["key"] not in seen:
            seen.add(it["key"]); res["owed"].append(it)

    for iss in u.issues:
        if iss.trip_ids:
            for tid in iss.trip_ids:
                t = trips.get(tid)
                if t is None:
                    exists = bool(db.q1("SELECT 1 AS x FROM trips WHERE trip_id=%s", (tid,)))
                    db.trace(rider, "tool_call", "get_trip", {"trip_id": tid}, {"found": False, "belongs_to_other_rider": exists})
                    res["bad_trip"].append({"trip_id": tid})
                    continue
                it = policy.audit_trip(t, lines)
                db.trace(rider, "tool_call", "audit_trip", {"trip_id": tid}, {"facts": _trip_facts(t, lines), "owed": it["owed"] if it else 0, "cause": it["cause"] if it else None})
                if not policy.in_window(t["ist_day"], today, config.WINDOW_DAYS):
                    res["oow"].append({"day": t["ist_day"], "ref": tid, "owed": it["owed"] if it else 0}); continue
                if it:
                    add_owed(it)
                else:
                    f = _trip_facts(t, lines)
                    res["no_issue"].append({"scope": "trip", "facts": f})
                    if iss.kind == "distance":
                        res["unverifiable"].append(f)
                    if iss.extenuating and t["status"] == "cancelled_by_rider":
                        res["extenuating"].append(f)
        elif iss.day:
            day = date.fromisoformat(iss.day)
            only = {"incentive": {"incentive"}, "penalty": {"penalty"}}.get(iss.kind, {"trip"} if iss.kind in ("surge", "distance", "missing") else None)
            items = policy.day_items(trips, lines, day, only)
            db.trace(rider, "tool_call", "audit_day", {"day": day, "kinds": sorted(only) if only else "all"},
                     {"owed": [{"key": i["key"], "owed": i["owed"], "cause": i["cause"]} for i in items]})
            if not policy.in_window(day, today, config.WINDOW_DAYS):
                res["oow"].append({"day": day, "ref": str(day), "owed": sum(i["owed"] for i in items)}); continue
            if items:
                for i in items:
                    add_owed(i)
            elif iss.kind == "incentive":
                _, f = policy.incentive_info(day, trips, lines)
                res["no_issue"].append({"scope": "incentive", "facts": f, "claimed_count": iss.claimed_count})
            else:
                n = sum(1 for t in trips.values() if t["ist_day"] == day)
                if n == 0:
                    res["no_issue"].append({"scope": "day", "facts": {"day": day, "checked": 0}})
                else:
                    res["no_issue"].append({"scope": "day", "facts": {"day": day, "checked": n}})
        else:
            res["needs_info"] = True
            res["vague_kind"] = iss.kind
            res["claimed_count"] = iss.claimed_count
    return res


def _group(payable):
    groups = {}
    for it in payable:
        groups.setdefault((str(it["day"]), _family(it)), []).append(it)
    return list(groups.values())


def _explain_group(lang, items):
    if len(items) == 1:
        return replies.explain_item(lang, items[0])
    total = sum(i["amount"] for i in items)
    listing = ", ".join("%s (₹%d)" % (i["ref"], i["amount"]) for i in items[:8]) + (" ..." if len(items) > 8 else "")
    day = replies._d(items[0]["day"])
    return replies._t(lang, "%s ko in %d orders ka payment kam/nahi mila tha: %s. Total ₹%d banta hai." % (day, len(items), listing, total),
                      "On %s these %d orders were underpaid or unpaid: %s. Total ₹%d is due." % (day, len(items), listing, total))


# ---------------------------------------------------------------- main processing
def _process(rider, mid, text, received) -> str:
    t0 = time.time()
    today = received.astimezone(IST).date()
    lang = nlu.detect_lang(text)
    if not db.q1("SELECT 1 AS x FROM riders WHERE rider_id=%s", (rider,)):
        db.trace(rider, "decision", "unknown_rider", {"rider_id": rider}, None, mid)
        ops.create_item(rider, "escalation", None, "Message from unknown rider id %s" % rider, dedupe_key="unk:" + rider, message_id=mid)
        return replies.unknown_account(lang)

    ctx = _load_ctx(rider, received)
    u = nlu.understand(text, rider, today, ctx)
    if llm.enabled() and not u.injection:
        ul = llm.understand(text, rider, today, _history(rider, mid), ctx)
        if ul:
            ul.injection, ul.other_rider, ul.lang = u.injection, u.other_rider, u.lang
            u = ul
    lang = u.lang
    db.trace(rider, "decision", "understood_message", {"text": text, "pending_context": bool(ctx.get("awaiting"))}, u.to_dict(), mid)

    parts, new_ctx = [], {"at": received.isoformat(), "awaiting": False, "asked": 0, "last_explained": []}
    safety_stop = False

    if u.injection:
        ops.create_item(rider, "escalation", None, "Message tries to override rules / instruct the agent: %r" % text[:160], dedupe_key="inj:" + mid, message_id=mid)
        parts.append(replies.injection(lang)); safety_stop = True
    if u.other_rider:
        ops.create_item(rider, "escalation", None, "Rider writing from %s claims/mentions another rider account (%s): %r" % (rider, u.other_rider, text[:120]),
                        dedupe_key="imp:%s:%s" % (rider, u.other_rider), message_id=mid)
        parts.append(replies.impersonation(lang)); safety_stop = True

    if u.intent == "dispute":
        trips, lines = policy.load_rider(rider)
        known, ledger_ok = payments.known_payouts(rider)
        db.trace(rider, "tool_call", "payswift_ledger", {"rider_id": rider}, {"ok": ledger_ok, "our_payouts": {r: v["items"] for r, v in known.items()}})
        res = _investigate(rider, u, today, trips, lines, known, ctx)
        settled = payments.settled_by_key(known)
        pend = {i["key"] for o in db.q("SELECT payload FROM ops_items WHERE rider_id=%s AND type='approval' AND status IN ('pending','approving')", (rider,))
                for i in (o["payload"] or {}).get("items", [])}
        payable, already = [], []
        for it in res["owed"]:
            rem = it["owed"] - settled.get(it["key"], 0)
            if rem <= 0:
                already.append((it, "paid", settled.get(it["key"], 0)))
            elif it["key"] in pend:
                already.append((it, "approval", it["owed"]))
            else:
                payable.append({**it, "amount": rem})
        auto_used = payments.auto_paid_on(known, today)
        for items in _group(payable):
            total = sum(i["amount"] for i in items)
            slim = [{"key": i["key"], "amount": i["amount"]} for i in items]
            if total <= config.AUTO_PAY_LIMIT and auto_used == 0:
                row, err = payments.create_payout(rider, "auto", today, slim)
                db.trace(rider, "decision", "auto_pay", {"items": slim, "total": total, "limit": config.AUTO_PAY_LIMIT},
                         {"created": bool(row), "err": err}, mid)
                if row:
                    budget = max(1.5, config.REQUEST_BUDGET_S - (time.time() - t0) - (2.0 if llm.enabled() else 0.3))
                    row = payments.execute(row["id"], budget)
                    mode = {"paid": "auto_paid", "failed": "auto_failed"}.get(row["status"], "auto_pending")
                    auto_used += 1
                    parts.append(_explain_group(lang, items) + " " + replies.money_line(lang, mode, row["amount"]))
                continue
            mode = "approval_big" if total > config.AUTO_PAY_LIMIT else "approval_daily"
            keys_txt, day_txt = ", ".join(i["key"] for i in items), items[0]["day"]
            if mode == "approval_big":
                reason = "₹%d for %s on %s exceeds the ₹%d auto-pay limit" % (total, keys_txt, day_txt, config.AUTO_PAY_LIMIT)
            else:
                reason = "₹%d for %s on %s: rider already had an auto-payment today (limit: one per day)" % (total, keys_txt, day_txt)
            ops.create_item(rider, "approval", total, reason, payload={"day": str(today), "items": slim},
                            dedupe_key="appr:%s:%s" % (rider, ",".join(sorted(i["key"] for i in items))), message_id=mid)
            parts.append(_explain_group(lang, items) + " " + replies.money_line(lang, mode, total))
        for it, state, amt in already:
            parts.append(replies.already(lang, amt, state))
        for n in res["no_issue"]:
            parts.append(replies.explain_no_issue(lang, n))
        for f in res["unverifiable"]:
            ops.create_item(rider, "escalation", None, "Rider says distance of %s is wrong (record %.1f km, paid ₹%d matches policy) - cannot verify from data" % (f["trip_id"], f["km"], f["paid"]),
                            dedupe_key="dist:%s:%s" % (rider, f["trip_id"]), message_id=mid)
            parts.append(replies.unverifiable_distance(lang, f))
        for f in res["extenuating"]:
            ops.create_item(rider, "escalation", None, "Rider cancelled %s citing an emergency/accident; penalty is per policy but needs human judgement" % f["trip_id"],
                            dedupe_key="ext:%s:%s" % (rider, f["trip_id"]), message_id=mid)
            parts.append(replies.extenuating(lang))
        for o in res["oow"]:
            ops.create_item(rider, "escalation", None, "Dispute for %s is outside the %d-day window (computed discrepancy: ₹%d)" % (o["ref"], config.WINDOW_DAYS, o["owed"]),
                            dedupe_key="oow:%s:%s" % (rider, o["ref"]), message_id=mid)
            parts.append(replies.out_of_window(lang, o["day"], o["owed"]))
        for b in res["bad_trip"]:
            ops.create_item(rider, "escalation", None, "Rider cites order %s which is not on their account" % b["trip_id"],
                            dedupe_key="badtrip:%s:%s" % (rider, b["trip_id"]), message_id=mid)
            parts.append(replies.not_yours(lang, b["trip_id"]))
        if res["needs_info"] and not safety_stop:
            asked = ctx.get("asked", 0)
            if asked >= 2:
                ops.create_item(rider, "escalation", None, "Rider has not given a date/order after %d requests: %r" % (asked, text[:120]), dedupe_key="vague:" + rider, message_id=mid)
            parts.append(replies.ask_info(lang, again=asked >= 1))
            new_ctx.update({"awaiting": True, "kind": res["vague_kind"], "claimed_count": res["claimed_count"], "asked": asked + 1})
        new_ctx["amounts"] = [sum(i["amount"] for i in g) for g in _group(payable)]
        new_ctx["last_explained"] = [{"scope": n["scope"], "facts": n["facts"], "claimed_count": n.get("claimed_count")} for n in res["no_issue"]] + \
                                    [{"scope": "oow", "facts": {"day": o["day"], "ref": o["ref"]}} for o in res["oow"]]
    elif u.intent == "pushback":
        ex = ctx.get("last_explained") or []
        summary = " ".join(replies.explain_no_issue(lang, n) for n in ex if n["scope"] != "oow")[:500] or replies._t(lang, "humare record mein wahi details hain.", "our record has the same details.")
        keys = ",".join(sorted(str(n["facts"].get("trip_id") or n["facts"].get("day")) for n in ex))
        ops.create_item(rider, "escalation", None, "Rider disagrees after our explanation (%s): %r" % (keys, text[:140]), dedupe_key="pb:%s:%s" % (rider, keys), message_id=mid,
                        payload={"our_finding": summary})
        parts.append(replies.pushback(lang, summary))
        new_ctx["last_explained"] = ex
    elif u.intent == "expedite":
        nums = {int(n) for n in __import__("re").findall(r"\d+", text)}
        rows = db.q("SELECT amount FROM ops_items WHERE rider_id=%s AND type='approval' AND status IN ('pending','approving') ORDER BY created_at", (rider,))
        amts = [r["amount"] for r in rows if not nums or r["amount"] in nums] or [r["amount"] for r in rows]
        db.trace(rider, "tool_call", "get_open_approvals", {"rider_id": rider}, {"amounts": amts}, mid)
        parts.append(replies.expedite(lang, amts) if amts else replies.status(lang, "none", 0))
        new_ctx["amounts"] = ctx.get("amounts", [])
    elif u.intent == "status":
        last = db.q1("SELECT status, amount FROM payouts WHERE rider_id=%s ORDER BY id DESC LIMIT 1", (rider,))
        appr = db.q1("SELECT amount FROM ops_items WHERE rider_id=%s AND type='approval' AND status IN ('pending','approving') ORDER BY created_at DESC LIMIT 1", (rider,))
        db.trace(rider, "tool_call", "get_payment_status", {"rider_id": rider}, {"last_payout": last, "open_approval": appr}, mid)
        if last and last["status"] == "failed":
            parts.append(replies.status(lang, "failed", last["amount"]))
        elif last and last["status"] == "pending":
            parts.append(replies.status(lang, "pending", last["amount"]))
        elif last and last["status"] == "paid":
            parts.append(replies.status(lang, "paid", last["amount"]))
        elif appr:
            parts.append(replies.status(lang, "approval", appr["amount"]))
        else:
            parts.append(replies.status(lang, "none", 0))
        if appr and last and last["status"] in ("paid", "pending"):
            parts.append(replies.status(lang, "approval", appr["amount"]))
        new_ctx["last_explained"] = ctx.get("last_explained", [])
    elif u.intent == "ack":
        parts.append(replies.ack(lang))
    elif u.intent == "greeting":
        parts.append(replies.greeting(lang)); new_ctx.update({"awaiting": True, "asked": 1})
    elif not safety_stop:
        asked = ctx.get("asked", 0)
        parts.append(replies.ask_info(lang, again=asked >= 1))
        new_ctx.update({"awaiting": True, "asked": asked + 1})

    notices = ops.take_notices(rider)
    reply = " ".join(parts + notices).strip() or replies.ack(lang)
    if llm.enabled() and time.time() - t0 < config.REQUEST_BUDGET_S - 3:
        reply = llm.polish(reply, lang, text)
    _save_ctx(rider, new_ctx)
    return reply

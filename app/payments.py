"""Everything that creates or executes a payout. The invariants live here, in code:
   * amount == what policy says is still owed (never more), integer rupees 1..10000
   * one deterministic reference + idempotency key per payout => replays can never double-pay
   * PaySwift's ledger (not our DB) is consulted to see what has already been paid
   * the vendor must get an answer in ~10 s, so we try inside the request and let a worker finish the rest
"""
import hashlib, threading, time, logging
from datetime import date
from . import db, payswift, policy, config

log = logging.getLogger("qd.payments")


def make_reference(kind, rider, day, items):  # items: [{key, amount}]
    return "QD|%s|%s|%s|%s" % (kind, rider, day, ";".join("%s=%d" % (i["key"], i["amount"]) for i in items))


def parse_reference(ref: str):
    try:
        tag, kind, rider, day, items = ref.split("|", 4)
        if tag != "QD":
            return None
        parsed = {}
        for part in items.split(";"):
            k, _, v = part.rpartition("=")
            parsed[k] = int(v)
        return {"kind": kind, "rider": rider, "day": day, "items": parsed}
    except Exception:
        return None


def idem_key(reference: str) -> str:
    return "qd-" + hashlib.sha1(reference.encode()).hexdigest()[:24]


def known_payouts(rider_id):
    """Union of our own payout records and PaySwift's ledger, keyed by reference.
    Returns (dict ref -> {kind, day, items, status, source}, ledger_ok)."""
    out = {}
    for p in db.q("SELECT reference,kind,day,items,status FROM payouts WHERE rider_id=%s AND status IN ('pending','paid')", (rider_id,)):
        out[p["reference"]] = {"kind": p["kind"], "day": str(p["day"]), "status": p["status"], "source": "db",
                               "items": {i["key"]: i["amount"] for i in p["items"]}}
    led = payswift.ledger(rider_id)
    if led is not None:
        for e in led:
            pr = parse_reference(e.get("reference", ""))
            if pr and pr["rider"] == rider_id and e["reference"] not in out:
                out[e["reference"]] = {"kind": pr["kind"], "day": pr["day"], "items": pr["items"], "status": "paid", "source": "payswift"}
    return out, led is not None


def settled_by_key(known) -> dict:
    s = {}
    for v in known.values():
        for k, a in v["items"].items():
            s[k] = s.get(k, 0) + a
    return s


def auto_paid_on(known, day) -> int:
    return sum(1 for v in known.values() if v["kind"] == "auto" and v["day"] == str(day))


def current_owed(key, trips, lines):
    """Policy discrepancy for an item key right now (before subtracting what we already paid)."""
    typ, _, ref = key.partition(":")
    if typ in ("trip", "pen") and ref in trips:
        it = policy.audit_trip(trips[ref], lines)
        return it["owed"] if it and it["key"] == key else 0
    if typ == "inc":
        it, _ = policy.incentive_info(date.fromisoformat(ref), trips, lines)
        return it["owed"] if it else 0
    return 0


def create_payout(rider_id, kind, day, items, ops_item_id=None):
    """items: [{key, amount}]. Re-verifies against policy + known payouts, then records a pending payout.
    Returns (row | None, error | None)."""
    trips, lines = policy.load_rider(rider_id)
    known, _ = known_payouts(rider_id)
    settled = settled_by_key(known)
    safe = []
    for i in items:
        remaining = current_owed(i["key"], trips, lines) - settled.get(i["key"], 0)
        amt = min(int(i["amount"]), remaining)
        if amt > 0:
            safe.append({"key": i["key"], "amount": amt})
    total = sum(i["amount"] for i in safe)
    if not safe or not (1 <= total <= 10000):
        return None, "nothing_owed" if not safe else "amount_out_of_range"
    ref = make_reference(kind, rider_id, day, safe)
    row = db.q1("""INSERT INTO payouts(rider_id,kind,day,amount,reference,idem_key,items,ops_item_id)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (reference) DO UPDATE SET reference=EXCLUDED.reference
                   RETURNING *""", (rider_id, kind, day, total, ref, idem_key(ref), db.J(safe), ops_item_id))
    db.trace(rider_id, "decision", "payout_recorded", {"items": safe, "kind": kind}, {"payout_id": row["id"], "amount": total, "reference": ref})
    return row, None


def _mark_paid(row, payswift_id):
    db.q("UPDATE payouts SET status='paid', payswift_id=%s, paid_at=now(), last_error=NULL WHERE id=%s", (payswift_id, row["id"]))
    db.trace(row["rider_id"], "tool_call", "payswift_confirmed", {"reference": row["reference"]}, {"payout_id": payswift_id, "status": "paid"})


def execute(payout_id, budget_s: float):
    """Drive a payout to completion within budget_s. Returns the final DB row (status 'paid' or 'pending'/'failed')."""
    deadline = time.time() + budget_s
    row = db.q1("""UPDATE payouts SET next_attempt_at = now() + interval '20 seconds'
                   WHERE id=%s AND status='pending' AND next_attempt_at <= now() RETURNING *""", (payout_id,))
    if row is None:                      # someone else is on it (worker) or already done
        return db.q1("SELECT * FROM payouts WHERE id=%s", (payout_id,))
    rid, ref = row["rider_id"], row["reference"]
    err = None
    while time.time() < deadline and payswift.blocked_for() <= 0:
        # 1. reconcile first: a previous 504 / crash may already have created it
        led = payswift.ledger(rid, timeout=min(3.0, max(0.5, deadline - time.time())))
        hit = next((e for e in (led or []) if e.get("reference") == ref), None)
        if hit:
            _mark_paid(row, hit["payout_id"])
            return db.q1("SELECT * FROM payouts WHERE id=%s", (payout_id,))
        left = deadline - time.time()
        if left < 1.2:
            break
        outcome, body = payswift.create_payout(rid, row["amount"], ref, row["idem_key"], timeout=min(4.0, left - 0.3))
        db.q("UPDATE payouts SET attempts=attempts+1 WHERE id=%s", (payout_id,))
        db.trace(rid, "tool_call", "payswift_create_payout",
                 {"rider_id": rid, "amount": row["amount"], "reference": ref, "idempotency_key": row["idem_key"]},
                 {"outcome": outcome, **{k: body.get(k) for k in ("payout_id", "status", "error") if isinstance(body, dict)}})
        if outcome in ("created", "replayed"):
            _mark_paid(row, body.get("payout_id"))
            return db.q1("SELECT * FROM payouts WHERE id=%s", (payout_id,))
        if outcome == "rejected":
            db.q("UPDATE payouts SET status='failed', last_error=%s WHERE id=%s", (str(body)[:300], payout_id))
            db.trace(rid, "error", "payswift_rejected", {"reference": ref}, body)
            from . import ops
            ops.create_item(rid, "escalation", None, "PaySwift rejected payout %s: %s" % (ref, str(body)[:150]),
                            dedupe_key="payfail:" + ref)
            return db.q1("SELECT * FROM payouts WHERE id=%s", (payout_id,))
        err = outcome
        if outcome == "retry":
            time.sleep(0.3)
        elif outcome == "unknown" and isinstance(body, dict) and body.get("status") == 409:
            time.sleep(min(1.0, max(0.0, deadline - time.time() - 1.2)))   # let the in-flight attempt finish
        # 'unknown' (timeout/504): loop -> ledger reconcile, then retry with the SAME key
    nxt = max(payswift.blocked_for(), min(60, 2 ** min(row["attempts"] + 1, 6)))
    db.q("UPDATE payouts SET last_error=%s, next_attempt_at = now() + make_interval(secs => %s) WHERE id=%s", (err, nxt, payout_id))
    return db.q1("SELECT * FROM payouts WHERE id=%s", (payout_id,))


def _worker_loop(stop: threading.Event):
    while not stop.is_set():
        try:
            if payswift.blocked_for() <= 0:
                rows = db.q("SELECT id, attempts, rider_id, reference FROM payouts WHERE status='pending' AND next_attempt_at <= now() ORDER BY id LIMIT 5")
                for r in rows:
                    if r["attempts"] >= 25:
                        db.q("UPDATE payouts SET status='failed', last_error='gave up after 25 attempts' WHERE id=%s", (r["id"],))
                        from . import ops
                        ops.create_item(r["rider_id"], "escalation", None, "Payout stuck after 25 attempts: " + r["reference"], dedupe_key="payfail:" + r["reference"])
                        continue
                    execute(r["id"], 12.0)
        except Exception:
            log.exception("payout worker error")
        stop.wait(1.5)


def start_worker():
    stop = threading.Event()
    t = threading.Thread(target=_worker_loop, args=(stop,), daemon=True, name="payout-worker")
    t.start()
    return stop

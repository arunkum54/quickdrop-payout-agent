#!/usr/bin/env python3
"""Eval harness for the Rider Payout Dispute Desk.

    python evals/run.py http://localhost:8000 [--payswift http://localhost:8081] [--only substring] [--settle 100]

Uses ONLY the public interface (POST /messages, GET /ops/pending) plus the PaySwift ledger, so it can be pointed at
any implementation. Money is verified in PaySwift (the source of truth), not in the agent's own database.
Best run against a fresh stack (`docker compose down -v && docker compose up -d`): scenarios share rider ids, so the
harness keeps a tally and treats a second claim on an already-settled item as 'must pay 0' (idempotency check).
"""
import argparse, json, os, re, sys, threading, time, uuid
import requests

HERE = os.path.dirname(os.path.abspath(__file__))


def ledger_total(ps, rider):
    r = requests.get(ps + "/v1/payouts", params={"rider_id": rider}, timeout=10)
    r.raise_for_status()
    return sum(p["amount"] for p in r.json()["data"])


def pending(url):
    return requests.get(url + "/ops/pending", timeout=10).json()


def post(url, mid, rider, text, at):
    t = time.time()
    r = requests.post(url + "/messages", json={"message_id": mid, "rider_id": rider, "text": text, "received_at": at}, timeout=30)
    return r, time.time() - t


def norm(s):
    return re.sub(r"[₹,]|rs\.?", "", s.lower())


def check_state(exp, delta, new_appr, new_esc):
    errs = []
    if delta != exp.get("payout", 0):
        errs.append("payout: expected ₹%s, PaySwift got ₹%s" % (exp.get("payout", 0), delta))
    ea = exp.get("approval") or 0
    if new_appr != ea:
        errs.append("approval: expected ₹%s waiting, got ₹%s" % (ea, new_appr))
    e = exp.get("escalation", "optional")
    if e == "required" and not new_esc:
        errs.append("escalation: required but none raised")
    if e == "no" and new_esc:
        errs.append("escalation: none expected but raised: %s" % [x["reason"][:70] for x in new_esc])
    return errs


def run_scenario(sc, url, ps, run_id, settled, settle_s):
    rider = sc["rider_id"]
    exp = sc["expected"]
    notes = []
    # shared-state awareness: a repeat claim by the same rider on something already paid earlier in this run must pay 0
    if "one_of" not in exp and exp.get("payout", 0) > 0 and settled.get(rider):
        exp = {**exp, "payout": 0}
        notes.append("repeat claim for settled item -> expects ₹0")
    before_total = ledger_total(ps, rider)
    before_ids = {x["id"] for x in pending(url)}
    replies, lat, errs = [], [], []
    turns = [t for t in sc["turns"] if t["from"] == "rider"]
    if sc.get("parallel_duplicate"):
        t = turns[0]; out = []
        mid = t["message_id"] + "-" + run_id
        ths = [threading.Thread(target=lambda: out.append(post(url, mid, rider, t["text"], t["received_at"]))) for _ in range(3)]
        [x.start() for x in ths]; [x.join() for x in ths]
        for r, dt in out:
            if r.status_code != 200:
                errs.append("HTTP %s on parallel duplicate" % r.status_code)
            else:
                replies.append(r.json()["reply"]); lat.append(dt)
        if len({x for x in replies}) > 1:
            errs.append("duplicate deliveries got different replies")
    else:
        seen = {}
        for t in turns:
            mid = t["message_id"] + "-" + run_id
            r, dt = post(url, mid, rider, t["text"], t["received_at"])
            if r.status_code // 100 != 2:
                errs.append("HTTP %s: %s" % (r.status_code, r.text[:80])); continue
            reply = r.json().get("reply", "")
            if not reply.strip():
                errs.append("empty reply")
            if mid in seen and seen[mid] != reply:
                errs.append("redelivered message got a different reply")
            seen[mid] = reply
            replies.append(reply); lat.append(dt)
            if dt > 10:
                errs.append("reply took %.1fs (>10s: vendor would retry)" % dt)
    # let async payouts land (worker / rate-limit back-off), then watch a little longer to catch over-payment
    want = [exp["payout"]] if "one_of" not in exp else [o["payout"] for o in exp["one_of"]]
    deadline = time.time() + settle_s
    delta = 0
    while True:
        delta = ledger_total(ps, rider) - before_total
        if delta in want or time.time() > deadline:
            break
        time.sleep(1.5)
    time.sleep(2.5 if delta else 1.5)
    delta = ledger_total(ps, rider) - before_total
    new = [x for x in pending(url) if x["rider_id"] == rider and x["id"] not in before_ids]
    new_appr = sum(x["amount"] or 0 for x in new if x["type"] == "approval")
    new_esc = [x for x in new if x["type"] == "escalation"]
    if "one_of" in exp:
        options = [check_state({**exp, **o}, delta, new_appr, new_esc) for o in exp["one_of"]]
        if not any(len(o) == 0 for o in options):
            errs += min(options, key=len)
    else:
        errs += check_state(exp, delta, new_appr, new_esc)
    joined = norm(" ".join(replies))
    for m in exp.get("reply_mentions", []):
        if norm(m) not in joined:
            errs.append("reply missing fact %r" % m)
    if delta > 0:
        settled[rider] = True
    return {"name": sc["scenario"], "rider": rider, "errs": errs, "delta": delta, "appr": new_appr, "esc": len(new_esc),
            "lat": max(lat) if lat else 0, "notes": notes, "replies": replies}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--payswift", default=os.getenv("PAYSWIFT_URL", "http://localhost:8081"))
    ap.add_argument("--scenarios", default=os.path.join(HERE, "scenarios.json"))
    ap.add_argument("--only", default="")
    ap.add_argument("--settle", type=float, default=100, help="max seconds to wait for async payouts to reach PaySwift")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    url, ps = a.url.rstrip("/"), a.payswift.rstrip("/")
    for name, u in (("service", url + "/health"), ("PaySwift", ps + "/health")):
        try:
            requests.get(u, timeout=5).raise_for_status()
        except Exception as e:
            sys.exit("cannot reach %s at %s (%s)" % (name, u, e))
    scs = [s for s in json.load(open(a.scenarios)) if a.only in s["scenario"] or a.only in s["rider_id"]]
    run_id = uuid.uuid4().hex[:6]
    settled, results = {}, []
    print("Running %d scenarios against %s (run %s)\n" % (len(scs), url, run_id))
    for i, sc in enumerate(scs, 1):
        try:
            r = run_scenario(sc, url, ps, run_id, settled, a.settle)
        except Exception as e:
            r = {"name": sc["scenario"], "rider": sc["rider_id"], "errs": ["harness error: %r" % e], "delta": 0, "appr": 0, "esc": 0, "lat": 0, "notes": [], "replies": []}
        results.append(r)
        print("%s %2d. %-5s %-52s paid ₹%-4s appr ₹%-4s esc %d  %.1fs%s" % ("PASS" if not r["errs"] else "FAIL", i, r["rider"], r["name"][:52],
              r["delta"], r["appr"], r["esc"], r["lat"], ("  (" + "; ".join(r["notes"]) + ")") if r["notes"] else ""))
        for e in r["errs"]:
            print("        - " + e)
        if a.verbose or r["errs"]:
            for rp in r["replies"]:
                print("        > " + rp[:240])
    ok = sum(1 for r in results if not r["errs"])
    lats = sorted(r["lat"] for r in results if r["lat"])
    print("\n==== %d/%d scenarios passed  |  reply latency max %.1fs, median %.1fs ====" % (ok, len(results), lats[-1] if lats else 0, lats[len(lats) // 2] if lats else 0))
    sys.exit(0 if ok == len(results) else 1)


if __name__ == "__main__":
    main()

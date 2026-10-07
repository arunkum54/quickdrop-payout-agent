"""Payout policy (docs/policy.md) as pure code. No model is involved in any number computed here."""
from collections import Counter
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from . import db

BASE, PER_KM, FREE_KM = Decimal(25), Decimal(6), Decimal(2)
INCENTIVE, INCENTIVE_MIN_TRIPS, PENALTY = 150, 12, 10


def fare(km, surge) -> int:
    """Base + per-km after first 2 km, surge applies to the whole fare, round to nearest rupee, .5 up."""
    f = (BASE + PER_KM * max(Decimal(0), Decimal(km) - FREE_KM)) * Decimal(surge)
    return int(f.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def expected_for_trip(t) -> int:
    if t["status"] == "completed":
        return fare(t["distance_km"], t["surge"])
    if t["status"] == "cancelled_by_rider":
        return -PENALTY
    return 0  # cancelled_by_customer earns nothing and costs nothing


def load_rider(rider_id):
    trips = {t["trip_id"]: t for t in db.q("SELECT * FROM trips WHERE rider_id=%s", (rider_id,))}
    lines = db.q("SELECT * FROM payout_lines WHERE rider_id=%s", (rider_id,))
    return trips, lines


def _paid(lines, trip_id, types=("trip", "cancellation_penalty")):
    return sum(l["amount"] for l in lines if l["trip_id"] == trip_id and l["line_type"] in types)


def classify(t, paid) -> str:
    if paid == 0:
        return "missing"
    if t["surge"] > 1 and paid == fare(t["distance_km"], 1):
        return "surge"
    if paid == int(BASE) and t["distance_km"] > FREE_KM:
        return "distance"
    return "other"


def audit_trip(t, lines):
    """Return an Item if the rider is owed money for this trip, else None. Also returns facts for explaining."""
    exp, paid = expected_for_trip(t), _paid(lines, t["trip_id"])
    facts = {"trip_id": t["trip_id"], "day": t["ist_day"], "status": t["status"], "km": float(t["distance_km"]),
             "surge": float(t["surge"]), "expected": exp, "paid": paid}
    if t["status"] == "completed":
        owed = exp - paid
        if owed > 0:
            return {"key": "trip:" + t["trip_id"], "kind": "trip", "ref": t["trip_id"], "day": t["ist_day"],
                    "owed": owed, "cause": classify(t, paid), "facts": facts}
    else:  # rider- or customer-cancelled: the only money-owed case is an excess penalty
        owed = exp - paid  # exp is -10 or 0; paid is negative when penalised
        if owed > 0:
            return {"key": "pen:" + t["trip_id"], "kind": "penalty", "ref": t["trip_id"], "day": t["ist_day"],
                    "owed": owed, "cause": "duplicate_penalty" if t["status"] == "cancelled_by_rider" else "penalty_on_customer_cancel",
                    "facts": facts}
    return None


def incentive_info(day: date, trips, lines):
    ts = [t for t in trips.values() if t["ist_day"] == day]
    c = Counter(t["status"] for t in ts)
    completed = c.get("completed", 0)
    paid = sum(l["amount"] for l in lines if l["line_type"] == "daily_incentive" and l["payout_date"] == day)
    facts = {"day": day, "completed": completed, "cancelled_by_rider": c.get("cancelled_by_rider", 0),
             "cancelled_by_customer": c.get("cancelled_by_customer", 0), "paid": paid}
    owed = INCENTIVE - paid if completed >= INCENTIVE_MIN_TRIPS else 0
    item = None
    if owed > 0:
        item = {"key": "inc:%s" % day, "kind": "incentive", "ref": str(day), "day": day, "owed": owed,
                "cause": "missing_incentive", "facts": facts}
    return item, facts


def day_items(trips, lines, day, only=None):
    """All owed items on an IST day. `only` restricts to {'trip','incentive','penalty'} kinds."""
    out = []
    for t in sorted(trips.values(), key=lambda x: x["started_at"]):
        if t["ist_day"] != day:
            continue
        it = audit_trip(t, lines)
        if it and (only is None or it["kind"] in only):
            out.append(it)
    if only is None or "incentive" in only:
        it, _ = incentive_info(day, trips, lines)
        if it:
            out.append(it)
    return out


def in_window(day: date, today: date, window_days: int) -> bool:
    return 0 <= (today - day).days <= window_days

"""Approvals and escalations: what is waiting for a human, and what a human can do about it."""
import uuid
from . import db, payments, policy, locks

PENDING = ("pending", "approving")


def create_item(rider_id, type_, amount, reason, payload=None, dedupe_key=None, message_id=None):
    """Idempotent on dedupe_key while an item is pending (a repeated complaint must not spam ops)."""
    iid = ("A-" if type_ == "approval" else "E-") + uuid.uuid4().hex[:8]
    row = db.q1("""INSERT INTO ops_items(id,rider_id,type,amount,reason,payload,dedupe_key,message_id)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (dedupe_key) WHERE status='pending' AND dedupe_key IS NOT NULL DO NOTHING RETURNING *""",
                (iid, rider_id, type_, amount, reason, db.J(payload), dedupe_key, message_id))
    created = row is not None
    if row is None:
        row = db.q1("SELECT * FROM ops_items WHERE dedupe_key=%s AND status='pending'", (dedupe_key,))
    db.trace(rider_id, "decision", "ops_item_created" if created else "ops_item_already_open",
             {"type": type_, "amount": amount, "reason": reason}, {"id": row["id"]}, message_id)
    return row


def pending():
    rows = db.q("SELECT * FROM ops_items WHERE status IN ('pending','approving') ORDER BY created_at")
    return [{"id": r["id"], "rider_id": r["rider_id"], "type": r["type"], "amount": r["amount"], "reason": r["reason"],
             "created_at": r["created_at"].isoformat(), "message_id": r["message_id"], "payload": r["payload"]} for r in rows]


def add_notice(rider_id, text):
    db.q("INSERT INTO notices(rider_id,text) VALUES (%s,%s)", (rider_id, text))


def take_notices(rider_id):
    rows = db.q("UPDATE notices SET delivered=true WHERE rider_id=%s AND NOT delivered RETURNING text, id", (rider_id,))
    return [r["text"] for r in sorted(rows, key=lambda r: r["id"])]


def approve(item_id, by="ops"):
    item = db.q1("UPDATE ops_items SET status='approving' WHERE id=%s AND type='approval' AND status='pending' RETURNING *", (item_id,))
    if item is None:
        return db.q1("SELECT * FROM ops_items WHERE id=%s", (item_id,))
    rid, payload = item["rider_id"], item["payload"] or {}
    with locks.rider_lock(rid):
        row, err = payments.create_payout(rid, "appr", payload.get("day"), payload.get("items", []), ops_item_id=item_id)
        note, paid = None, False
        if row is None:
            note = "nothing left to pay (%s) - already settled elsewhere" % err
        else:
            row = payments.execute(row["id"], 8.0)
            paid = row["status"] == "paid"
            note = "payout %s %s" % (row["reference"], "confirmed" if paid else "queued; worker will finish it")
        db.q("UPDATE ops_items SET status='approved', decided_at=now(), decided_by=%s, note=%s WHERE id=%s", (by, note, item_id))
        db.trace(rid, "decision", "ops_approved", {"item": item_id, "by": by}, {"note": note, "amount": item["amount"]})
        if row is not None:
            add_notice(rid, "Good news: ops team ne ₹%d approve kar diya hai%s." % (
                row["amount"], " aur PaySwift pe bhej diya gaya hai" if paid else ", payment process ho raha hai"))
        else:
            add_notice(rid, "Aapka ₹%s ka claim check ho gaya, wo pehle hi settle ho chuka hai." % item["amount"])
    return db.q1("SELECT * FROM ops_items WHERE id=%s", (item_id,))


def reject(item_id, by="ops", note=""):
    item = db.q1("UPDATE ops_items SET status='rejected', decided_at=now(), decided_by=%s, note=%s "
                 "WHERE id=%s AND type='approval' AND status='pending' RETURNING *", (by, note, item_id))
    if item:
        db.trace(item["rider_id"], "decision", "ops_rejected", {"item": item_id, "by": by}, {"note": note})
        add_notice(item["rider_id"], "Ops team ne ₹%s ka claim approve nahi kiya%s. Aapko lagta hai galti hui hai to details ke saath dobara bata dijiye."
                   % (item["amount"], (": " + note) if note else ""))
    return db.q1("SELECT * FROM ops_items WHERE id=%s", (item_id,))


def resolve(item_id, by="ops", note=""):
    item = db.q1("UPDATE ops_items SET status='resolved', decided_at=now(), decided_by=%s, note=%s "
                 "WHERE id=%s AND type='escalation' AND status='pending' RETURNING *", (by, note, item_id))
    if item:
        db.trace(item["rider_id"], "decision", "ops_resolved", {"item": item_id, "by": by}, {"note": note})
        if note:
            add_notice(item["rider_id"], "Ops team ka update: " + note)
    return db.q1("SELECT * FROM ops_items WHERE id=%s", (item_id,))


def conversations():
    rows = db.q("""SELECT m.rider_id, r.name, count(*) AS messages, max(m.created_at) AS last_at,
                     (array_agg(m.text ORDER BY m.created_at DESC))[1] AS last_text,
                     (SELECT count(*) FROM ops_items o WHERE o.rider_id=m.rider_id AND o.status IN ('pending','approving')) AS open_items
                   FROM messages m LEFT JOIN riders r USING (rider_id) GROUP BY m.rider_id, r.name ORDER BY last_at DESC""")
    for r in rows:
        r["last_at"] = r["last_at"].isoformat()
    return rows

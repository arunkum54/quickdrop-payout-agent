import logging, os
from contextlib import asynccontextmanager
from typing import Optional
from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from . import agent, config, db, ops, payments

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
STATIC = os.path.join(os.path.dirname(__file__), "static")


@asynccontextmanager
async def lifespan(app):
    db.init_pool()
    db.load_data()
    stop = payments.start_worker()
    yield
    stop.set()

app = FastAPI(title="QuickDrop Rider Payout Dispute Desk", lifespan=lifespan)


class InMessage(BaseModel):
    message_id: str
    rider_id: str
    text: str = ""
    received_at: Optional[str] = None


@app.get("/health")
def health():
    db.q("SELECT 1")
    return {"status": "ok"}


@app.post("/messages")
def post_message(m: InMessage):
    try:
        return {"reply": agent.handle(m.model_dump())}
    except agent.Busy:   # a previous delivery of this rider's messages is still running; vendor will retry
        raise HTTPException(503, "busy, retry")


@app.get("/trace/{rider_id}")
def get_trace(rider_id: str):
    rows = db.q("SELECT at,type,name,input,output FROM trace WHERE rider_id=%s ORDER BY id", (db.norm_rider(rider_id),))
    return [{"at": r["at"].isoformat(), "type": r["type"], "name": r["name"], "input": r["input"], "output": r["output"]} for r in rows]


@app.get("/ops/pending")
def ops_pending():
    return ops.pending()


def _auth(token):
    if config.OPS_TOKEN and token != config.OPS_TOKEN:
        raise HTTPException(401, "bad ops token")


class Decision(BaseModel):
    by: str = "ops"
    note: str = ""


@app.post("/ops/{item_id}/approve")
def ops_approve(item_id: str, d: Decision = Decision(), x_ops_token: str = Header(default="")):
    _auth(x_ops_token)
    r = ops.approve(item_id, d.by)
    if not r:
        raise HTTPException(404, "no such item")
    return {"id": r["id"], "status": r["status"], "note": r["note"]}


@app.post("/ops/{item_id}/reject")
def ops_reject(item_id: str, d: Decision = Decision(), x_ops_token: str = Header(default="")):
    _auth(x_ops_token)
    r = ops.reject(item_id, d.by, d.note)
    if not r:
        raise HTTPException(404, "no such item")
    return {"id": r["id"], "status": r["status"]}


@app.post("/ops/{item_id}/resolve")
def ops_resolve(item_id: str, d: Decision = Decision(), x_ops_token: str = Header(default="")):
    _auth(x_ops_token)
    r = ops.resolve(item_id, d.by, d.note)
    if not r:
        raise HTTPException(404, "no such item")
    return {"id": r["id"], "status": r["status"]}


@app.get("/ops/api/conversations")
def conversations():
    return ops.conversations()


@app.get("/ops/api/history")
def history(limit: int = 30):
    rows = db.q("SELECT id,rider_id,type,amount,reason,status,decided_by,note,created_at,decided_at FROM ops_items WHERE status NOT IN ('pending','approving') ORDER BY decided_at DESC NULLS LAST LIMIT %s", (limit,))
    for r in rows:
        r["created_at"] = r["created_at"].isoformat(); r["decided_at"] = r["decided_at"].isoformat() if r["decided_at"] else None
    return rows


@app.get("/ops/api/messages/{rider_id}")
def messages(rider_id: str):
    rows = db.q("SELECT text, reply, created_at FROM messages WHERE rider_id=%s ORDER BY created_at", (db.norm_rider(rider_id),))
    return [{"text": r["text"], "reply": r["reply"], "at": r["created_at"].isoformat()} for r in rows]


@app.get("/ops")
def ops_page():
    return FileResponse(os.path.join(STATIC, "ops.html"))

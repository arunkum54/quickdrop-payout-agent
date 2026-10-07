"""A scriptable PaySwift stand-in for deterministic failure tests (the real sandbox only fails randomly)."""
import threading, time, uuid
import uvicorn
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse


class FakePaySwift:
    def __init__(self, port=8099):
        self.port, self.ledger, self.keys, self.script, self.posts = port, [], {}, [], 0
        app = FastAPI()

        @app.get("/health")
        def health():
            return {"status": "ok"}

        @app.get("/v1/payouts")
        def get(rider_id: str = None):
            d = [p for p in self.ledger if rider_id in (None, p["rider_id"])]
            return {"data": d, "count": len(d)}

        @app.post("/v1/payouts")
        async def post(req: Request, idempotency_key: str = Header(default=None)):
            body = await req.json()
            self.posts += 1
            mode = self.script.pop(0) if self.script else "ok"
            if mode == "503":
                return JSONResponse({"error": "service_unavailable"}, 503)
            if mode == "429":
                return JSONResponse({"error": "rate_limited"}, 429)
            if mode == "inprogress":
                return JSONResponse({"error": "request_in_progress", "message": "still being processed"}, 409)
            if idempotency_key and idempotency_key in self.keys:
                old = self.keys[idempotency_key]
                if (old["rider_id"], old["amount"], old["reference"]) != (body["rider_id"], body["amount"], body["reference"]):
                    return JSONResponse({"error": "idempotency_key_reused"}, 409)
                return JSONResponse(old, 200)
            p = {"payout_id": "pout_" + uuid.uuid4().hex[:12], **body, "status": "processed", "created_at": "2026-10-06T00:00:00Z"}
            self.ledger.append(p)
            if idempotency_key:
                self.keys[idempotency_key] = p
            if mode == "504":      # created, but the caller sees a timeout-ish error
                time.sleep(0.1)
                return JSONResponse({"error": "gateway_timeout"}, 504)
            return JSONResponse(p, 201)

        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self):
        self.thread.start()
        for _ in range(50):
            if self.server.started:
                return
            time.sleep(0.1)

    def total(self, rider):
        return sum(p["amount"] for p in self.ledger if p["rider_id"] == rider)

    def reset(self):
        self.ledger.clear(); self.keys.clear(); self.script.clear(); self.posts = 0

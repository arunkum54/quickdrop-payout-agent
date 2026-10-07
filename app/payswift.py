"""PaySwift client. Facts learned by probing the sandbox (chaos=on):
  * 503 = nothing created (safe to retry); 504 / timeout = payout MAY exist (it often does) -> never blind-retry
    without an Idempotency-Key, and reconcile against the ledger.
  * Same key + same body -> 200 replay of the original; same key still running -> 409 request_in_progress (transient!);
    same key + different body -> 409 (permanent).
  * ~>2 req/s sustained trips a *global* 429 block of ~60 s, so we pace POSTs and back off on any 429.
"""
import threading, time, logging
import httpx
from . import config

log = logging.getLogger("qd.payswift")
_gate = threading.Lock()
_last_post = 0.0
_blocked_until = 0.0
_client = httpx.Client(base_url=config.PAYSWIFT_BASE_URL, timeout=httpx.Timeout(15.0, connect=3.0))


def blocked_for() -> float:
    return max(0.0, _blocked_until - time.time())


def block(seconds=None):
    global _blocked_until
    _blocked_until = max(_blocked_until, time.time() + (seconds or config.PAYSWIFT_BLOCK_S))


def ledger(rider_id=None, timeout=4.0):
    """Returns the list of payouts, or None if PaySwift can't be reached."""
    try:
        r = _client.get("/v1/payouts", params={"rider_id": rider_id} if rider_id else None, timeout=timeout)
        if r.status_code == 200:
            return r.json().get("data", [])
    except Exception as e:
        log.warning("ledger fetch failed: %s", e)
    return None


def create_payout(rider_id: str, amount: int, reference: str, idem_key: str, timeout: float):
    """One POST, paced by the global gate. Returns (outcome, body) with outcome in
    created | replayed | retry | unknown | blocked | rejected."""
    global _last_post
    with _gate:
        wait = config.PAYSWIFT_MIN_GAP_S - (time.time() - _last_post)
        if wait > 0:
            time.sleep(wait)
        if blocked_for() > 0:
            return "blocked", {"error": "client_side_block", "retry_in": round(blocked_for(), 1)}
        _last_post = time.time()
    try:
        r = _client.post("/v1/payouts", json={"rider_id": rider_id, "amount": amount, "reference": reference},
                         headers={"Idempotency-Key": idem_key}, timeout=timeout)
    except (httpx.TimeoutException, httpx.TransportError) as e:
        return "unknown", {"error": type(e).__name__}
    try:
        body = r.json()
    except Exception:
        body = {"raw": r.text[:200]}
    if r.status_code == 201:
        return "created", body
    if r.status_code == 200:
        return "replayed", body
    if r.status_code == 429:
        block()
        return "blocked", body
    if r.status_code == 503:
        return "retry", body
    if r.status_code == 409 and isinstance(body, dict) and body.get("error") == "request_in_progress":
        return "unknown", body | {"status": 409}   # our own earlier (slow) attempt is still running: reconcile, don't give up
    if r.status_code in (504, 502, 500):
        return "unknown", body | {"status": r.status_code}
    return "rejected", body | {"status": r.status_code}   # 400 / 409 etc: do not retry

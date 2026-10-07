import threading
from collections import defaultdict
_guard = threading.Lock()
_locks = defaultdict(threading.RLock)


def rider_lock(rider_id: str) -> threading.RLock:
    """Serialises everything that touches one rider (messages, ops approvals). Single-process by design;
    cross-process safety still holds because payouts/ops items are guarded by unique constraints."""
    with _guard:
        return _locks[rider_id]

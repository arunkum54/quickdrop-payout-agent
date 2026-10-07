import os, sys, time
import pytest
os.environ.setdefault("DATABASE_URL", "postgresql://qd:qd@localhost:5432/qdtest")
os.environ["PAYSWIFT_BASE_URL"] = "http://127.0.0.1:8099"
os.environ["PAYSWIFT_MIN_GAP_S"] = "0.05"
os.environ["PAYSWIFT_BLOCK_S"] = "2"
os.environ["LLM_API_KEY"] = ""
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))
from fake_payswift import FakePaySwift  # noqa: E402


@pytest.fixture(scope="session")
def fake():
    f = FakePaySwift(); f.start(); return f


@pytest.fixture(scope="session")
def client(fake):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def clean(client, fake):
    from app import db, payswift
    db.q("TRUNCATE messages, trace, context, payouts, ops_items, notices RESTART IDENTITY")
    fake.reset(); payswift._blocked_until = 0.0
    yield


class Rider:
    def __init__(self, client, rid, day="2026-09-22"):
        self.c, self.rid, self.day, self.n = client, rid, day, 0

    def say(self, text, mid=None, day=None):
        self.n += 1
        r = self.c.post("/messages", json={"message_id": mid or "w.%s.%d.%d" % (self.rid, self.n, time.time_ns()), "rider_id": self.rid,
                                            "text": text, "received_at": (day or self.day) + "T10:00:00+05:30"})
        assert r.status_code == 200, r.text
        return r.json()["reply"]


@pytest.fixture
def rider(client):
    return lambda rid, day="2026-09-22": Rider(client, rid, day)

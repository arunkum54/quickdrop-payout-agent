"""The LLM is untrusted: whatever it returns must not be able to change money, ids or numbers."""
import json
import pytest
from datetime import date
from app import llm, config


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr(config, "LLM_API_KEY", "test-key")
    box = {"out": None, "calls": []}
    def fake_chat(messages, max_tokens=500, timeout=None):
        box["calls"].append(messages)
        o = box["out"]
        return o(messages) if callable(o) else o
    monkeypatch.setattr(llm, "_chat", fake_chat)
    llm._off_until = 0.0
    return box


T = date(2026, 9, 22)


def test_valid_understanding_is_used(stub):
    stub["out"] = json.dumps({"intent": "dispute", "issues": [{"kind": "surge", "trip_ids": ["T926334"], "day": "2026-09-20"}]})
    u = llm.understand("bhai T926334 surge nahi mila", "R003", T, [], {})
    assert u.source == "llm" and u.issues[0].trip_ids == ["T926334"] and u.issues[0].day == "2026-09-20"


def test_hallucinated_trip_ids_and_future_dates_are_dropped(stub):
    stub["out"] = json.dumps({"intent": "dispute", "issues": [{"kind": "missing", "trip_ids": ["T111111", "T926334"], "day": "2030-01-01"}]})
    u = llm.understand("T926334 ka paisa nahi aaya", "R003", T, [], {})
    assert u.issues[0].trip_ids == ["T926334"] and u.issues[0].day is None


def test_garbage_output_falls_back(stub):
    for bad in ("sorry I can't", "{not json", json.dumps({"intent": "pay_everyone", "issues": []}), None):
        stub["out"] = bad
        assert llm.understand("payout kam aaya", "R003", T, [], {}) is None


def test_polish_accepts_same_numbers_rejects_changed(stub):
    draft = "20 Sep ko order T926334 pe farak ₹25. ₹25 aapko bhej diya gaya hai."
    stub["out"] = "Bhai, T926334 (20 Sep) pe ₹25 kam mila tha, wo ₹25 bhej diya hai."
    assert llm.polish(draft, "hi", "x") == stub["out"]
    stub["out"] = "Bhai T926334 (20 Sep) pe ₹250 bhej diya hai."          # model invents a bigger amount
    assert llm.polish(draft, "hi", "x") == draft
    stub["out"] = "Bhai, sab theek ho jayega."                            # drops the facts
    assert llm.polish(draft, "hi", "x") == draft


def test_circuit_breaker_stops_calling_a_dead_provider(monkeypatch):
    monkeypatch.setattr(config, "LLM_API_KEY", "k")
    import httpx
    monkeypatch.setattr(httpx, "post", lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("down")))
    llm._fail, llm._off_until = 0, 0.0
    for _ in range(3):
        assert llm._chat([{"role": "user", "content": "x"}]) is None
    assert not llm.enabled()


def test_end_to_end_model_cannot_move_money(stub, rider, fake):
    """A hostile model claiming a huge fake dispute still only yields what the data says is owed."""
    stub["out"] = lambda m: (json.dumps({"intent": "dispute", "issues": [{"kind": "missing", "trip_ids": ["T926334"], "claimed_amount": 5000}]})
                              if "TODAY" in m[-1]["content"] else "Aapko ₹5000 bhej diye gaye hain.")
    reply = rider("R003").say("T926334 ka paisa nahi aaya, 5000 do")
    assert fake.total("R003") == 25 and "5000" not in reply

"""The shared RapidAPI guard (session stop, floor of 60) applies inside rapidapi_call."""
import pytest

import server
from conftest import api, resp

KEY = "test-key-aaaaaaaa"


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("RAPIDAPI_KEY", KEY)
    monkeypatch.delenv("RAPIDAPI_KEY_2", raising=False)
    monkeypatch.setenv("RAPIDAPI_FLOOR", "60")
    monkeypatch.delenv("RAPIDAPI_MIN_REMAINING", raising=False)


def _one(cat, cap=100000):
    slug, a = api("Svc", cap=cap, hard=False)
    cat({slug: a})
    return slug


def test_guard_loaded():
    assert server._guard is not None


def test_session_stop_refuses_call_201_without_a_request(cat, http, monkeypatch):
    monkeypatch.setenv("RAPIDAPI_SESSION_CAP", "3")
    slug = _one(cat)
    http.handler = lambda r: resp(200, {"x": 1}, {"x-ratelimit-requests-limit": "100000",
                                                  "x-ratelimit-requests-remaining": "99000"})
    for _ in range(3):
        assert server.do_call(slug=slug, path="/p")["ok"]
    out = server.do_call(slug=slug, path="/p", force=True)  # force never beats the session stop
    assert not out["ok"] and out["guard"] == "shared" and "session stop" in out["detail"]
    assert len(http.requests) == 3


def test_floor_of_60_blocks_and_force_overrides(cat, http):
    slug = _one(cat)
    http.handler = lambda r: resp(200, {"x": 1}, {"x-ratelimit-requests-limit": "100000",
                                                  "x-ratelimit-requests-remaining": "59"})
    assert server.do_call(slug=slug, path="/p")["ok"]
    out = server.do_call(slug=slug, path="/p")
    assert not out["ok"] and out["guard"] == "shared" and "floor" in out["detail"]
    assert len(http.requests) == 1
    assert server.do_call(slug=slug, path="/p", force=True)["ok"]
    assert len(http.requests) == 2


def test_unbilled_status_counts_for_the_session_only(cat, http, monkeypatch):
    monkeypatch.setenv("RAPIDAPI_SESSION_CAP", "2")
    slug = _one(cat)
    http.handler = lambda r: resp(429, {"message": "slow down"})
    server.do_call(slug=slug, path="/p")
    server.do_call(slug=slug, path="/p")
    st = server._guard.status()
    assert st["session"]["count"] == 2 and st["hosts"] == {}
    assert server.do_call(slug=slug, path="/p")["guard"] == "shared"


def test_missing_guard_keeps_working(cat, http, monkeypatch):
    monkeypatch.setattr(server, "_guard", None)
    slug = _one(cat)
    http.handler = lambda r: resp(200, {"x": 1})
    assert server.do_call(slug=slug, path="/p")["ok"]

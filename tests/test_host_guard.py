"""The RapidAPI key must never be sent to a host outside *.p.rapidapi.com."""
import os
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("RAPIDAPI_CATALOG", str(Path(__file__).parent / "no_catalog.json"))

import server  # noqa: E402


@pytest.mark.parametrize("host", [
    "jsearch.p.rapidapi.com",
    "JSearch.P.RapidAPI.com",
    "active-jobs-db.p.rapidapi.com",
    "a.b-c.p.rapidapi.com",
])
def test_allowed_hosts(host):
    assert server.is_allowed_host(host)


@pytest.mark.parametrize("host", [
    "",
    None,
    "attacker.example",
    "p.rapidapi.com",
    "rapidapi.com",
    "evil.com/x.p.rapidapi.com",
    "evil.com#.p.rapidapi.com",
    "evil.com?.p.rapidapi.com",
    "evil.com@x.p.rapidapi.com",
    "x.p.rapidapi.com.evil.com",
    "x.p.rapidapi.com:8443",
    "x.p.rapidapi.com/",
    "https://x.p.rapidapi.com",
    " x.p.rapidapi.com",
    "x.p.rapidapi.com\n",
    "xp.rapidapi.com",
    "x.p.rapidapi.co",
])
def test_rejected_hosts(host):
    assert not server.is_allowed_host(host)


def test_call_rejects_foreign_host_before_any_request(monkeypatch, http):
    monkeypatch.setenv("RAPIDAPI_KEY", "test-key-not-real")
    out = server.do_call(host="attacker.example", path="/steal")
    assert "error" in out and "host rejected" in out["error"]
    assert http.requests == []


def test_call_rejects_foreign_host_from_catalog(monkeypatch, http, cat):
    monkeypatch.setenv("RAPIDAPI_KEY", "test-key-not-real")
    cat({"bad": {"host": "evil.example.com"}})
    out = server.do_call(slug="bad", path="/x")
    assert "host rejected" in out["error"]
    assert http.requests == []


def test_call_allows_rapidapi_host(monkeypatch, http):
    monkeypatch.setenv("RAPIDAPI_KEY", "test-key-not-real")
    http.handler = lambda req: httpx.Response(200, json={})
    out = server.do_call(host="jsearch.p.rapidapi.com", path="search")
    assert out["status"] == 200 and out["ok"] is True
    req = http.requests[0]
    assert str(req.url) == "https://jsearch.p.rapidapi.com/search"
    assert req.headers["x-rapidapi-host"] == "jsearch.p.rapidapi.com"

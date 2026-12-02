"""rapidapi_call: live quota headers, guards, error mapping, second key,
response shaping, usage-file atomicity."""
import json
import os
import threading
from datetime import datetime, timezone

import httpx
import pytest

import quota
import server
import shaping
from conftest import api, resp

KEY = "test-key-aaaaaaaa"


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("RAPIDAPI_KEY", KEY)
    monkeypatch.delenv("RAPIDAPI_KEY_2", raising=False)
    monkeypatch.delenv("RAPIDAPI_MIN_REMAINING", raising=False)


def hdr(limit=300, remaining=299, reset=None):
    h = {"x-ratelimit-requests-limit": str(limit), "x-ratelimit-requests-remaining": str(remaining)}
    if reset is not None:
        h["x-ratelimit-requests-reset"] = str(reset)
    return h


def one(cat, **kw):
    slug, a = api("Svc", **kw)
    cat({slug: a})
    return slug


def usage_data(usage):
    return json.loads(usage.read_text(encoding="utf-8"))


# ---- quota from live headers

def test_headers_captured_and_returned(cat, http, usage):
    slug = one(cat, cap=300)
    http.handler = lambda r: resp(200, {"x": 1}, hdr(300, 299, 86400))
    out = server.do_call(slug=slug, path="/p")
    assert out["ok"] and out["quota"]["remaining"] == 299 and out["quota"]["limit"] == 300
    assert out["quota"]["source"] == "live"
    rec = usage_data(usage)[slug]
    assert rec["count"] == 1
    live = rec["live"]
    assert live["remaining"] == 299 and live["limit"] == 300 and live["reset_s"] == 86400
    assert live["at"] and live["reset_at"] and live["month"] == rec["month"]
    assert server.rapidapi_quota(slug)["source"] == "live"
    assert server.rapidapi_quota(slug)["remaining"] == 299


def test_local_fallback_when_no_headers(cat, http, usage):
    slug = one(cat, cap=100)
    http.handler = lambda r: resp(200, {})
    out = server.do_call(slug=slug, path="/p")
    assert out["quota"]["source"] == "local" and out["quota"]["remaining"] == 99


def test_old_month_live_value_ignored(cat, usage):
    slug, a = api("Svc", cap=100)
    usage.write_text(json.dumps({slug: {"month": "2020-01", "count": 5, "live": {
        "limit": 100, "remaining": 1, "at": "2020-01-02T00:00:00+00:00", "month": "2020-01"}}}))
    q = quota.estimate(a, slug)
    assert q["source"] == "local" and q["remaining"] == 100  # old month counts as zero


def test_snapshot_never_blocks_and_is_marked_stale(cat, http, usage):
    slug = one(cat, cap=100, dashboard_usage_pct=100)
    http.handler = lambda r: resp(200, {})
    out = server.do_call(slug=slug, path="/p")
    assert out["ok"] is True
    q = server.rapidapi_quota(slug)
    assert q["snapshot_stale"] is True and q["remaining"] == 99


@pytest.mark.parametrize("status,counted", [
    (200, 1), (201, 1), (400, 1), (422, 1),
    (401, 0), (403, 0), (404, 0), (429, 0), (500, 0), (502, 0), (503, 0)])
def test_only_billed_statuses_are_counted(cat, http, usage, status, counted):
    slug = one(cat, cap=100)
    http.handler = lambda r: resp(status, {"m": "x"})
    server.do_call(slug=slug, path="/p")
    d = usage_data(usage) if usage.exists() else {}
    assert d.get(slug, {}).get("count", 0) == counted


def test_headers_stored_even_on_error_status(cat, http, usage):
    slug = one(cat, cap=300)
    http.handler = lambda r: resp(429, {"m": "limit"}, {**hdr(300, 0), "retry-after": "30"})
    out = server.do_call(slug=slug, path="/p")
    assert out["ok"] is False and out["status"] == 429
    assert usage_data(usage)[slug]["live"]["remaining"] == 0
    assert usage_data(usage)[slug]["count"] == 0


# ---- guards

def test_floor_blocks_at_or_under_two(cat, http, usage):
    slug = one(cat, cap=300)
    http.handler = lambda r: resp(200, {}, hdr(300, 2))
    assert server.do_call(slug=slug, path="/p")["ok"]       # sets live remaining = 2
    n = len(http.requests)
    out = server.do_call(slug=slug, path="/p")
    assert out["ok"] is False and out["guard"] == "floor" and "floor of 2" in out["hint"]
    assert len(http.requests) == n                           # blocked before any request
    forced = server.do_call(slug=slug, path="/p", force=True)
    assert forced["ok"] is True and len(http.requests) == n + 1


def test_floor_env_override(cat, http, usage, monkeypatch):
    slug = one(cat, cap=300)
    http.handler = lambda r: resp(200, {}, hdr(300, 5))
    server.do_call(slug=slug, path="/p")
    assert server.do_call(slug=slug, path="/p")["ok"]        # 5 > default floor 2
    monkeypatch.setenv("RAPIDAPI_MIN_REMAINING", "5")
    assert server.do_call(slug=slug, path="/p")["guard"] == "floor"


def test_hard_cap_by_local_count(cat, http, usage):
    slug = one(cat, cap=2)
    http.handler = lambda r: resp(200, {})
    assert server.do_call(slug=slug, path="/p")["ok"]
    assert server.do_call(slug=slug, path="/p")["ok"]
    out = server.do_call(slug=slug, path="/p")
    assert out["guard"] == "hard_cap"


def test_overage_blocks_and_states_price(cat, http, usage):
    slug = one(cat, cap=500, hard=False, overage="$0.005/request above 500")
    http.handler = lambda r: resp(200, {})
    out = server.do_call(slug=slug, path="/p")
    assert out["ok"] is False and out["guard"] == "overage"
    assert "$0.005/request above 500" in out["hint"]
    assert http.requests == []
    assert server.do_call(slug=slug, path="/p", force=True)["ok"]


def test_bandwidth_charge_blocks(cat, http, usage):
    slug = one(cat, overage="$0.001/1MB bandwidth")
    assert server.do_call(slug=slug, path="/p")["guard"] == "overage"


@pytest.mark.parametrize("ov", [None, False, "unknown"])
def test_no_known_charge_does_not_block(cat, http, usage, ov):
    slug = one(cat, overage=ov)
    http.handler = lambda r: resp(200, {})
    assert server.do_call(slug=slug, path="/p")["ok"]


def test_method_validated(cat, http):
    out = server.do_call(host="a.p.rapidapi.com", path="/", method="TRACE")
    assert out["ok"] is False and "not allowed" in out["error"]
    assert http.requests == []
    http.handler = lambda r: resp(200, {})
    assert server.do_call(host="a.p.rapidapi.com", path="/", method="post", json_body={"a": 1})["ok"]
    assert http.requests[0].method == "POST"


# ---- error mapping

@pytest.mark.parametrize("status", [401, 403])
def test_auth_errors(cat, http, status):
    slug = one(cat)
    http.handler = lambda r: resp(status, {"message": "You are not subscribed to this API."})
    out = server.do_call(slug=slug, path="/p")
    assert out["ok"] is False and out["status"] == status
    assert out["error"] == "key rejected or not subscribed to this API"
    assert "not subscribed" in out["body_excerpt"] and out["hint"]


def test_404_without_ratelimit_headers(cat, http):
    slug = one(cat)
    http.handler = lambda r: resp(404, {"message": "Endpoint '/p' does not exist"})
    out = server.do_call(slug=slug, path="/p")
    assert out["error"].startswith("wrong path, or not subscribed")
    assert "same 404 for both" in out["error"]


def test_404_with_ratelimit_headers_is_a_real_not_found(cat, http):
    slug = one(cat)
    http.handler = lambda r: resp(404, {"m": "no such id"}, hdr())
    out = server.do_call(slug=slug, path="/p")
    assert out["error"].startswith("not found at the provider")


def test_429_with_retry_after(cat, http):
    slug = one(cat)
    http.handler = lambda r: resp(429, {"m": "x"}, {"retry-after": "42"})
    out = server.do_call(slug=slug, path="/p")
    assert out["error"] == "rate or monthly limit reached (retry after 42)"
    assert out["retry_after"] == "42"


def test_5xx_provider_error(cat, http):
    slug = one(cat)
    http.handler = lambda r: resp(502, "<html>bad gateway</html>")
    out = server.do_call(slug=slug, path="/p")
    assert out["error"] == "provider error" and out["status"] == 502
    assert out["body_excerpt"].startswith("<html>")


def test_body_excerpt_is_short(cat, http):
    slug = one(cat)
    http.handler = lambda r: resp(500, "x" * 5000)
    assert len(server.do_call(slug=slug, path="/p")["body_excerpt"]) == 500


def test_key_never_echoed_back(cat, http):
    slug = one(cat)
    http.handler = lambda r: resp(500, "echo " + r.headers["x-rapidapi-key"])
    out = server.do_call(slug=slug, path="/p")
    assert KEY not in json.dumps(out) and "***" in out["body_excerpt"]


def test_missing_key(monkeypatch, cat):
    monkeypatch.delenv("RAPIDAPI_KEY")
    out = server.do_call(host="a.p.rapidapi.com")
    assert out["ok"] is False and "RAPIDAPI_KEY" in out["error"]
    assert "rotate" not in json.dumps(out).lower() and "compromised" not in json.dumps(out).lower()


def test_network_error_structured(cat, http):
    def boom(r):
        raise httpx.ConnectTimeout("slow")
    http.handler = boom
    out = server.do_call(host="a.p.rapidapi.com", path="/")
    assert out["ok"] is False and "request failed" in out["error"]


def test_dead_api_call_carries_warning(cat, http):
    slug = one(cat, status="dead", status_evidence="DELISTED")
    http.handler = lambda r: resp(200, {})
    assert "DELISTED" in server.do_call(slug=slug, path="/p")["warning"]


# ---- second key

def test_second_key_retry_once_on_not_subscribed(cat, http, monkeypatch):
    monkeypatch.setenv("RAPIDAPI_KEY_2", "second-key-bbbbbbbb")
    slug = one(cat)

    def handler(r):
        if r.headers["x-rapidapi-key"] == KEY:
            return resp(404, {"message": "Endpoint '/p' does not exist"})
        return resp(200, {"ok": 1}, hdr(10, 9))
    http.handler = handler
    out = server.do_call(slug=slug, path="/p")
    assert out["ok"] and out["key_used"] == "secondary"
    assert [r.headers["x-rapidapi-key"] for r in http.requests] == [KEY, "second-key-bbbbbbbb"]
    assert "second-key-bbbbbbbb" not in json.dumps(out)


def test_second_key_retry_also_on_403_but_only_once(cat, http, monkeypatch):
    monkeypatch.setenv("RAPIDAPI_KEY_2", "second-key-bbbbbbbb")
    slug = one(cat)
    http.handler = lambda r: resp(403, {"m": "not subscribed"})
    out = server.do_call(slug=slug, path="/p")
    assert out["ok"] is False and len(http.requests) == 2


def test_second_key_dormant_when_identical(cat, http, monkeypatch):
    monkeypatch.setenv("RAPIDAPI_KEY_2", KEY)
    slug = one(cat)
    http.handler = lambda r: resp(404, {"m": "x"})
    server.do_call(slug=slug, path="/p")
    assert len(http.requests) == 1


def test_second_key_not_used_for_other_failures(cat, http, monkeypatch):
    monkeypatch.setenv("RAPIDAPI_KEY_2", "second-key-bbbbbbbb")
    slug = one(cat)
    for status, hd in ((500, {}), (429, {}), (404, hdr())):
        http.requests.clear()
        http.handler = lambda r, s=status, h=hd: resp(s, {"m": "x"}, h)
        server.do_call(slug=slug, path="/p")
        assert len(http.requests) == 1, status


# ---- response shaping

BIG = {"meta": {"total": 500}, "data": [{"id": i, "title": f"t{i}", "desc": "d" * 50,
                                         "company": {"name": f"c{i}", "size": i}} for i in range(100)]}


def test_fields_keep_dotted_paths():
    out, info = shaping.shape_body(BIG, fields=["data.title", "data.company.name", "meta.total", "nope.x"])
    assert out["meta"] == {"total": 500}
    assert out["data"][0] == {"title": "t0", "company": {"name": "c0"}}
    assert len(out["data"]) == 100
    assert info["fields_missing"] == ["nope.x"]


def test_max_items_reports_dropped():
    out, info = shaping.shape_body(BIG, max_items=5)
    assert len(out["data"]) == 5
    assert info["truncated"] is True and info["dropped"] == {"data": 95}


def test_max_chars_is_structural_and_valid_json():
    out, info = shaping.shape_body(BIG, max_chars=1500)
    text = json.dumps(out, separators=(",", ":"))
    assert len(text) <= 1500
    json.loads(text)
    assert info["truncated"] is True and info["dropped"]["data"] > 0
    assert isinstance(out["data"], list) and out["data"][0]["id"] == 0


def test_long_string_shrunk_not_cut_json():
    out, info = shaping.shape_body({"text": "w" * 50000}, max_chars=2000)
    assert len(json.dumps(out)) <= 2000 and info["truncated"]
    assert out["text"].startswith("w")


def test_small_body_untouched():
    out, info = shaping.shape_body({"a": 1}, max_chars=1000)
    assert out == {"a": 1} and info == {"truncated": False}


def test_plain_text_body_truncated_with_marker():
    out, info = shaping.shape_body("z" * 100, max_chars=10)
    assert out == "z" * 10 and info["truncated"] is True


def test_call_applies_shaping_and_marker(cat, http):
    slug = one(cat)
    http.handler = lambda r: resp(200, BIG)
    out = server.do_call(slug=slug, path="/p", max_items=3, fields=["data.id"])
    assert out["truncated"] is True and out["dropped"] == {"data": 97}
    assert out["body"]["data"] == [{"id": 0}, {"id": 1}, {"id": 2}]
    out2 = server.do_call(slug=slug, path="/p", max_chars=800)
    json.dumps(out2)
    assert out2["truncated"] is True and len(json.dumps(out2["body"])) <= 800


def test_call_without_truncation_has_flag_false(cat, http):
    slug = one(cat)
    http.handler = lambda r: resp(200, {"a": 1})
    out = server.do_call(slug=slug, path="/p")
    assert out["truncated"] is False and out["body"] == {"a": 1}


# ---- usage file atomicity

def test_concurrent_updates_do_not_lose_counts(cat, usage):
    def work():
        for _ in range(25):
            quota.record_response("s", 200, hdr(1000, 900))
    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert usage_data(usage)["s"]["count"] == 200
    leftovers = [p.name for p in usage.parent.iterdir() if p.name.startswith("usage.json.")]
    assert leftovers == []


def test_failed_replace_leaves_original_intact(usage, monkeypatch):
    quota.record_response("s", 200, {})
    before = usage.read_text()

    def bad(*a, **k):
        raise PermissionError("locked")
    monkeypatch.setattr(os, "replace", bad)
    monkeypatch.setattr(quota.time, "sleep", lambda s: None)
    quota.record_response("s", 200, {})        # must not raise
    assert usage.read_text() == before
    assert [p.name for p in usage.parent.iterdir() if ".tmp" in p.name] == []


def test_corrupt_usage_file_is_tolerated(usage):
    usage.write_text("{broken")
    quota.record_response("s", 200, {})
    assert usage_data(usage)["s"]["count"] == 1


def test_stale_lock_file_is_broken(usage):
    lock = usage.with_name(usage.name + ".lock")
    lock.write_text("x")
    old = lock.stat().st_mtime - 3600
    os.utime(lock, (old, old))
    quota.record_response("s", 200, {})
    assert usage_data(usage)["s"]["count"] == 1 and not lock.exists()


def test_call_tool_runs_in_worker_thread(cat, http):
    """The async tool must not run the blocking HTTP call on the event loop thread."""
    import asyncio
    seen = {}

    def handler(r):
        seen["thread"] = threading.current_thread()
        return resp(200, {})
    http.handler = handler
    slug = one(cat)
    asyncio.run(server.rapidapi_call(slug=slug, path="/p"))
    assert seen["thread"] is not threading.main_thread()

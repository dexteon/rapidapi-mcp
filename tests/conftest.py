"""Shared fixtures: an isolated catalog, usage file and a fake HTTP transport.
No test touches the network or the real catalog or usage file."""
import json
import os
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
os.environ.setdefault("RAPIDAPI_CATALOG", str(Path(__file__).parent / "no_catalog.json"))
os.environ.setdefault("RAPIDAPI_USAGE_FILE", str(Path(__file__).parent / "no_usage.json"))

import quota  # noqa: E402
import server  # noqa: E402


def api(name, host=None, category="tools", status="unverified", cap=100, hard=True,
        overage=None, search_for="", notes="", **extra):
    slug = name.lower().replace(" ", "-")
    d = {"name": name, "slug": slug, "vendor": "v", "host": host or f"{slug}.p.rapidapi.com",
         "category": category, "status": status, "status_evidence": None, "last_verified": None,
         "basic_plan": {"monthly_cap": cap, "hard_cap": hard, "overage": overage},
         "search_for": search_for, "notes": notes, "endpoints": []}
    d.update(extra)
    return slug, d


@pytest.fixture
def cat(tmp_path, monkeypatch):
    """Point the server at a temp catalog; returns a writer: cat(apis_dict)."""
    p = tmp_path / "rapidapi_catalog.json"
    monkeypatch.setattr(server.CATALOG, "path", p)
    monkeypatch.setattr(server.CATALOG, "_mtime", None)
    monkeypatch.setattr(server.CATALOG, "error", None)
    monkeypatch.setattr(server.CATALOG, "_apis", {})

    def write(apis: dict):
        p.write_text(json.dumps({"apis": apis}), encoding="utf-8")
        # make sure the mtime differs even on coarse clocks
        st = p.stat()
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
        return p
    write.path = p
    return write


@pytest.fixture(autouse=True)
def usage(tmp_path, monkeypatch):
    f = tmp_path / "usage.json"
    monkeypatch.setattr(quota, "USAGE_FILE", f)
    return f


@pytest.fixture
def http(monkeypatch):
    """Install a fake httpx client. Set http.handler = fn(request) -> httpx.Response.
    http.requests collects every request seen."""
    class Box:
        requests: list = []
        handler = None
    box = Box()
    box.requests = []

    def _h(request: httpx.Request) -> httpx.Response:
        box.requests.append(request)
        return box.handler(request)

    monkeypatch.setattr(server, "_CLIENT", httpx.Client(transport=httpx.MockTransport(_h)))
    return box


def resp(status=200, body=None, headers=None):
    h = {"content-type": "application/json"} if not isinstance(body, str) else {}
    h.update(headers or {})
    if isinstance(body, str):
        return httpx.Response(status, text=body, headers=h)
    return httpx.Response(status, json=body if body is not None else {}, headers=h)

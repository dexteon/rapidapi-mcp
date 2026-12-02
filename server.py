"""RapidAPI MCP: one server exposing your RapidAPI subscriptions.

RapidAPI shares a single x-rapidapi-key across the whole app, so one proxy tool
can reach any subscribed API. Discovery (search/describe) plus execution (call)
cover the whole catalog with 5 tools.

Run: python server.py   (stdio MCP server)

Env:
  RAPIDAPI_KEY           required. Your RapidAPI app key.
  RAPIDAPI_KEY_2         optional. A second account's key. Used for one retry, and
                         only when the first key gets a "not subscribed" answer and
                         the two values differ.
  RAPIDAPI_CATALOG       optional path to rapidapi_catalog.json
                         (default: %USERPROFILE%/Desktop/rapidapi_catalog.json).
                         Reloaded automatically when the file changes.
  RAPIDAPI_USAGE_FILE    optional path of the per-slug usage file
                         (default: ~/.rapidapi_mcp_usage.json).
  RAPIDAPI_MIN_REMAINING optional quota floor (default 2): calls are blocked when
                         the live remaining quota is at or under it, unless force=true.
"""
import asyncio
import atexit
import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Optional

import httpx
from mcp.server.fastmcp import FastMCP

import catalog
import quota
import shaping

try:  # shared guard: session stop at 200 calls and a floor of 60 left, across all callers
    import sys as _sys
    import os as _os
    _sys.path.insert(0, _os.environ.get("RAPIDAPI_GUARD_DIR", r"D:\DexProjects\claude-config\scripts"))
    import rapidapi_guard as _guard
except Exception as _exc:  # noqa: BLE001
    _guard = None
    import logging as _logging
    _logging.getLogger(__name__).warning("rapidapi_guard not importable (%s); shared stops are off",
                                         type(_exc).__name__)

mcp = FastMCP(
    "rapidapi-mcp",
    instructions=("one server exposing your RapidAPI subscriptions. Each API has a status: "
                  "active, unverified (not yet confirmed either way, still usable), "
                  "exhausted, dead (hidden by default), not_rapidapi (listed but not "
                  "callable here) or unsubscribed."))

CATALOG = catalog.Catalog()
CATALOG_PATH = CATALOG.path

ALLOWED_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
EXCERPT_CHARS = 500


def _apis() -> dict:
    return CATALOG.apis()


def _catalog_problem() -> Optional[dict]:
    """An error dict when the catalog is unusable (missing or never parsed)."""
    apis = _apis()
    if CATALOG.error and not apis:
        return {"ok": False, "error": f"catalog not loaded: {CATALOG.error}",
                "path": str(CATALOG.path)}
    return None


def _key() -> Optional[str]:
    return os.environ.get("RAPIDAPI_KEY") or None


def _key2() -> Optional[str]:
    return os.environ.get("RAPIDAPI_KEY_2") or None


def _mask(text: str) -> str:
    """Remove any key value from text that is about to be returned."""
    for k in (_key(), _key2()):
        if k and len(k) >= 8:
            text = text.replace(k, "***")
    return text


# The x-rapidapi-key header must only ever go to a RapidAPI gateway host.
# A host is accepted only if it is a bare DNS name ending in .p.rapidapi.com
# (no scheme, port, path, userinfo, query or fragment characters).
_RAPIDAPI_HOST_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+p\.rapidapi\.com$")


def is_allowed_host(host: Any) -> bool:
    """True only for a bare hostname under .p.rapidapi.com."""
    if not isinstance(host, str) or not host or len(host) > 253:
        return False
    return bool(_RAPIDAPI_HOST_RE.fullmatch(host.lower()))


# One shared client (connection pooling). Created lazily, after host validation.
_CLIENT: Optional[httpx.Client] = None
_CLIENT_LOCK = threading.Lock()


def _get_client() -> httpx.Client:
    global _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None:
            _CLIENT = httpx.Client(timeout=40, follow_redirects=False)
        return _CLIENT


@atexit.register
def _close_client() -> None:
    if _CLIENT is not None:
        try:
            _CLIENT.close()
        except Exception:
            pass


def _summary(slug: str, a: dict, usage: Optional[dict] = None) -> dict:
    bp = a.get("basic_plan") or {}
    st = catalog.effective_status(a)
    live = quota.live_info(slug, usage)
    out = {
        "slug": slug,
        "name": a.get("name"),
        "category": a.get("category"),
        "host": a.get("host"),
        "status": st,
        "last_verified": a.get("last_verified"),
        "search_for": a.get("search_for"),
        "monthly_cap": bp.get("monthly_cap"),
        "live_remaining": live.get("remaining") if live else None,
    }
    if st == "not_rapidapi":
        out["callable"] = False
        out["note"] = ("not callable through this server: this is not a RapidAPI API "
                       "(it uses its own host and auth)")
    elif st == "dead":
        out["note"] = f"dead: {a.get('status_evidence') or 'marked dead in the catalog'}"
    return out


@mcp.tool()
def rapidapi_categories(include_dead: bool = False) -> dict:
    """List RapidAPI categories with how many APIs each holds, plus a count per
    status. Dead (and unsubscribed) APIs are hidden unless include_dead=true."""
    problem = _catalog_problem()
    if problem:
        return problem
    apis = _apis()
    allowed = catalog.wanted_statuses("", include_dead)
    counts: dict[str, int] = {}
    by_status: dict[str, int] = {}
    shown = 0
    for a in apis.values():
        st = catalog.effective_status(a)
        by_status[st] = by_status.get(st, 0) + 1
        if allowed is not None and st not in allowed:
            continue
        shown += 1
        c = a.get("category", "other")
        counts[c] = counts.get(c, 0) + 1
    return {"total_apis": len(apis), "shown": shown, "status_counts": by_status,
            "categories": dict(sorted(counts.items()))}


@mcp.tool()
def rapidapi_search(query: str = "", category: str = "", limit: int = 25,
                    include_dead: bool = False, status: str = "") -> list[dict]:
    """Find APIs by keyword and/or category.

    query is split into words; every word must appear (any order) in the name,
    search_for, category or notes. Name matches rank above search_for above notes,
    then active before unverified before the rest. Dead and unsubscribed APIs are
    hidden unless include_dead=true. status filters to one or more statuses
    (comma separated: active, unverified, exhausted, dead, not_rapidapi,
    unsubscribed) and overrides the default hiding. Unverified is not inactive:
    those APIs are shown and may well work. not_rapidapi rows are shown but cannot
    be called here. Use rapidapi_describe(slug) for endpoints."""
    problem = _catalog_problem()
    if problem:
        return [problem]
    usage = quota._load()
    hits = catalog.search(_apis(), query, category, status, include_dead)
    return [_summary(s, a, usage) for s, a in hits[:max(limit, 0)]]


@mcp.tool()
def rapidapi_describe(slug: str) -> dict:
    """Full detail for one API: status and evidence, host, endpoints
    (method/path/purpose/key_params), plan, quota, notes. Use before rapidapi_call."""
    problem = _catalog_problem()
    if problem:
        return problem
    apis = _apis()
    a = apis.get(slug)
    if not a:
        hits = [s for s in apis if slug.lower() in s.lower()]
        return {"ok": False, "error": f"unknown slug '{slug}'", "did_you_mean": hits[:8]}
    st = catalog.effective_status(a)
    out = {
        "slug": slug, "name": a.get("name"), "vendor": a.get("vendor"),
        "category": a.get("category"), "host": a.get("host"),
        "status": st, "status_evidence": a.get("status_evidence"),
        "last_verified": a.get("last_verified"),
        "rapidapi_url": a.get("rapidapi_url"),
        "basic_plan": a.get("basic_plan"),
        "overage_charge": catalog.overage_charge(a),
        "plan_name": a.get("plan_name"), "price_usd": a.get("price_usd"),
        "quota": {k: v for k, v in quota.estimate(a, slug).items()
                  if k in ("source", "cap", "remaining", "live_at")},
        "usage_pct": a.get("dashboard_usage_pct"),
        "usage_pct_stale": "dashboard snapshot from May 2026, informational only",
        "search_for": a.get("search_for"), "returns": a.get("returns"),
        "notes": a.get("notes"), "endpoints": a.get("endpoints", []),
    }
    if st == "not_rapidapi":
        out["callable"] = False
    return out


def _fail(error: str, hint: str = "", status: Optional[int] = None, **extra) -> dict:
    out = {"ok": False, "status": status, "error": error, "hint": hint}
    out.update(extra)
    return out


def _error_for(status: int, headers: Any, has_live: bool) -> tuple[str, str, dict]:
    """(error, hint, extra) for a non-2xx response."""
    if status in (401, 403):
        return ("key rejected or not subscribed to this API",
                "Confirm the API is subscribed on the account that owns the key "
                "(rapidapi_describe shows the plan).", {})
    if status == 404 and not has_live:
        return ("wrong path, or not subscribed (the gateway returns the same 404 for both)",
                "Check the path with rapidapi_describe. If the path is right, the API is "
                "probably not subscribed on this key's account.", {})
    if status == 404:
        return ("not found at the provider (the request reached the API)",
                "Check the path and any ids in it.", {})
    if status == 429:
        ra = headers.get("retry-after") if headers is not None else None
        msg = "rate or monthly limit reached"
        extra = {}
        if ra:
            msg += f" (retry after {ra})"
            extra["retry_after"] = ra
        return (msg, "Wait and retry, or check rapidapi_quota for the monthly remainder.", extra)
    if status >= 500:
        return ("provider error", "The API's own server failed; retry later. This is not a "
                                  "key problem and is not counted against local quota.", {})
    if 300 <= status < 400:
        return (f"redirect (HTTP {status}) not followed",
                "The API moved; check its current host or path.", {})
    return (f"provider rejected the request (HTTP {status})",
            "Check params and json_body against rapidapi_describe.", {})


def _not_subscribed_class(status: int, has_live: bool) -> bool:
    return status in (401, 403) or (status == 404 and not has_live)


def _quota_block(slug: str, a: Optional[dict], live: dict) -> dict:
    if a is not None:
        e = quota.estimate(a, slug)
        return {"remaining": e["remaining"], "limit": e["cap"], "source": e["source"],
                "as_of": e["live_at"], "note": quota.note(a, slug)}
    if live:
        return {"remaining": live.get("remaining"), "limit": live.get("limit"),
                "source": "live", "as_of": None, "note": "from response headers"}
    return {"remaining": None, "limit": None, "source": "none", "as_of": None,
            "note": "no catalog entry and no rate-limit headers"}


def do_call(slug: str = "", path: str = "/", method: str = "GET",
            params: Optional[dict] = None, json_body: Optional[dict] = None,
            host: str = "", max_chars: int = 12000, force: bool = False,
            fields: Optional[list] = None, max_items: Optional[int] = None) -> dict:
    """Synchronous core of rapidapi_call (the tool runs it in a worker thread)."""
    key = _key()
    if not key:
        return _fail("RAPIDAPI_KEY not set in env", "Set RAPIDAPI_KEY for this server and "
                                                    "restart it.")
    method = (method or "GET").upper()
    if method not in ALLOWED_METHODS:
        return _fail(f"method '{method}' not allowed",
                     f"Use one of: {', '.join(ALLOWED_METHODS)}.")
    apis = _apis()
    a = apis.get(slug) if slug else None
    resolved_host = host
    if not resolved_host:
        if not a:
            why = f"unknown slug '{slug}' and no host given"
            if CATALOG.error:
                why += f" ({CATALOG.error})"
            return _fail(why)
        resolved_host = a.get("host")
    if not resolved_host:
        return _fail("could not resolve host")
    if not is_allowed_host(resolved_host):
        hint = ""
        if a is not None and catalog.effective_status(a) == "not_rapidapi":
            hint = "This catalog entry is not a RapidAPI API; call it directly, not through this server."
        return _fail("host rejected: only *.p.rapidapi.com hosts may receive the RapidAPI key",
                     hint, host=resolved_host)
    if not path.startswith("/"):
        path = "/" + path

    warning = None
    if a is not None:
        g = quota.guard(a, slug)
        if g and not force:
            return _fail("quota guard blocked call", g[1], guard=g[0],
                         detail=g[1], quota=_quota_block(slug, a, {}))
        if catalog.effective_status(a) == "dead":
            warning = f"catalog marks this API dead: {a.get('status_evidence') or 'no evidence recorded'}"

    url = f"https://{resolved_host}{path}"
    if httpx.URL(url).host != resolved_host.lower():
        return _fail("host rejected: built URL does not point at the RapidAPI host",
                     host=resolved_host)

    if _guard is not None:  # stricter result wins: the per-slug guard above AND this one
        ok, why = _guard.allow(resolved_host, force=force)
        if not ok:
            return _fail("shared guard blocked call", why, guard="shared", detail=why)

    def send(k: str) -> httpx.Response:
        try:
            resp = _get_client().request(
                method, url, params=params or None, json=json_body or None,
                headers={"x-rapidapi-host": resolved_host, "x-rapidapi-key": k})
        except Exception:
            if _guard is not None:
                _guard.record(resolved_host, 0, None)  # an attempt still counts toward the session stop
            raise
        if _guard is not None:
            _guard.record(resolved_host, resp.status_code, resp.headers)
        return resp

    used_secondary = False
    try:
        r = send(key)
        live = quota.parse_headers(r.headers)
        k2 = _key2()
        if k2 and k2 != key and _not_subscribed_class(r.status_code, bool(live)):
            r = send(k2)
            used_secondary = True
    except httpx.HTTPError as exc:
        return _fail(_mask(f"request failed: {exc}"),
                     "Network or timeout problem; retry later.", url=url)

    status = r.status_code
    live = quota.record_response(slug, status, r.headers) if slug else quota.parse_headers(r.headers)
    qblock = _quota_block(slug, a, live)

    ctype = r.headers.get("content-type", "")
    body: Any = r.text
    if "json" in ctype:
        try:
            body = r.json()
        except Exception:
            body = r.text

    extras: dict = {"host": resolved_host, "url": url, "quota": qblock}
    if used_secondary:
        extras["key_used"] = "secondary"
    if warning:
        extras["warning"] = warning

    if not (200 <= status < 300):
        err, hint, more = _error_for(status, r.headers, bool(live))
        excerpt = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
        return _fail(err, hint, status=status, body_excerpt=_mask(excerpt[:EXCERPT_CHARS]),
                     **more, **extras)

    shaped, info = shaping.shape_body(body, fields, max_items, max_chars)
    out = {"ok": True, "status": status, **extras, **info, "body": shaped}
    return out


@mcp.tool()
async def rapidapi_call(slug: str = "", path: str = "/", method: str = "GET",
                        params: Optional[dict] = None, json_body: Optional[dict] = None,
                        host: str = "", max_chars: int = 12000, force: bool = False,
                        fields: Optional[list[str]] = None,
                        max_items: Optional[int] = None) -> dict:
    """Call any subscribed RapidAPI endpoint through the shared key.

    Provide slug (resolves host from catalog) OR an explicit host. path is the
    endpoint path (e.g. '/active-ats-7d'). method is GET, POST, PUT, PATCH or
    DELETE. params = query string; json_body = POST body.

    Size control: fields = dotted paths to keep (e.g. ['data.title', 'data.url']);
    max_items cuts every array to that many items; max_chars bounds the whole
    body. When anything is cut the result is still valid JSON with truncated=true
    and the dropped counts.

    Results: {ok: true, status, body, quota: {remaining, limit, source}} or
    {ok: false, status, error, hint, body_excerpt}. The provider's rate-limit
    headers are recorded on every call, so quota.remaining is live truth.

    Blocked unless force=true: a live remaining quota at or under the floor
    (default 2), a hard cap reached by local count, or a plan with a known overage
    or bandwidth price (the message states the price)."""
    return await asyncio.to_thread(do_call, slug, path, method, params, json_body, host,
                                   max_chars, force, fields, max_items)


@mcp.tool()
def rapidapi_quota(slug: str = "", near_cap_only: bool = False) -> Any:
    """Monthly quota per API. Live remaining (from the provider's headers on the
    last call this month) when known, else the local call count against the
    catalog cap. The May 2026 dashboard snapshot is stale and not used.

    One slug returns that API's picture. No slug returns all APIs with a known cap
    (near_cap_only=true keeps those with 20% or less remaining)."""
    problem = _catalog_problem()
    if problem:
        return problem
    apis = _apis()
    usage = quota._load()
    if slug:
        a = apis.get(slug)
        if not a:
            return {"ok": False, "error": f"unknown slug '{slug}'"}
        return {"slug": slug, "status": catalog.effective_status(a),
                **quota.estimate(a, slug, usage)}
    out = []
    for s, a in apis.items():
        q = quota.estimate(a, s, usage)
        if q["cap"] is None or q["remaining"] is None:
            continue
        if near_cap_only and q["remaining"] > max(1, q["cap"] // 5):
            continue
        out.append({"slug": s, "name": a.get("name"), "status": catalog.effective_status(a),
                    "hard": q["hard"], "cap": q["cap"], "est_used": q["est_used"],
                    "remaining": q["remaining"], "source": q["source"],
                    "as_of": q["live_at"]})
    out.sort(key=lambda x: x["remaining"])
    return out


if __name__ == "__main__":
    mcp.run()

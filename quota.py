"""Quota tracking and guards for rapidapi-mcp.

Truth comes from the provider's own rate-limit headers, captured on every
response (x-ratelimit-requests-limit / -remaining / -reset) and stored per slug
with a timestamp. When no live value exists for the current month the local
call counter is used. The old dashboard snapshot (dashboard_usage_pct, last
harvested in May 2026) is kept as a field but is stale and never blocks a call.

Guards (see guard()):
- a plan with a known overage or bandwidth price (catalog basic_plan),
- live remaining at or under the floor (default 2, env RAPIDAPI_MIN_REMAINING),
- a hard-capped API whose local estimate has reached the cap.
All of them can be overridden per call with force=true.

The usage file is read-modify-written under a lock and replaced atomically, so
several MCP servers (one per open session) can share it.
"""
import json
import math
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import catalog

USAGE_FILE = Path(os.environ.get(
    "RAPIDAPI_USAGE_FILE", str(Path.home() / ".rapidapi_mcp_usage.json")))

DEFAULT_FLOOR = 2
# Statuses where the provider did not bill the request.
UNBILLED = {401, 403, 404, 429}

_thread_lock = threading.Lock()


def floor() -> int:
    try:
        return int(os.environ.get("RAPIDAPI_MIN_REMAINING", DEFAULT_FLOOR))
    except ValueError:
        return DEFAULT_FLOOR


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _month(dt: Optional[datetime] = None) -> str:
    return (dt or _now()).strftime("%Y-%m")


def is_billed(status: int) -> bool:
    """True when the provider counted the request against the plan: 2xx and
    4xx other than 401/403/404/429. Redirects and 5xx are not counted."""
    if status in UNBILLED:
        return False
    return 200 <= status < 300 or 400 <= status < 500


# ---------------------------------------------------------------- file io

@contextmanager
def _file_lock(timeout: float = 5.0, stale: float = 15.0):
    """Cross-process lock via an exclusive lock file. A lock older than `stale`
    seconds is treated as left by a crash and broken. If the lock cannot be had
    within `timeout`, proceed anyway rather than lose the update."""
    lock_path = USAGE_FILE.with_name(USAGE_FILE.name + ".lock")
    with _thread_lock:
        deadline = time.monotonic() + timeout
        fd = None
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                break
            except FileExistsError:
                try:
                    if time.time() - lock_path.stat().st_mtime > stale:
                        lock_path.unlink()
                        continue
                except OSError:
                    pass
                if time.monotonic() > deadline:
                    break
                time.sleep(0.02)
            except OSError:
                break
        try:
            yield
        finally:
            if fd is not None:
                os.close(fd)
                try:
                    lock_path.unlink()
                except OSError:
                    pass


def _load() -> dict:
    try:
        data = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(d: dict) -> None:
    """Write to a temp file then os.replace, so a crash never leaves a half file."""
    tmp = USAGE_FILE.with_name(USAGE_FILE.name + f".tmp{os.getpid()}.{threading.get_ident()}")
    try:
        tmp.write_text(json.dumps(d), encoding="utf-8")
        for attempt in range(5):  # Windows can refuse a replace while a reader holds the file
            try:
                os.replace(tmp, USAGE_FILE)
                return
            except PermissionError:
                time.sleep(0.02 * (attempt + 1))
        raise PermissionError(f"could not replace {USAGE_FILE}")
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _update(mutator) -> None:
    with _file_lock():
        d = _load()
        mutator(d)
        try:
            _save(d)
        except Exception:
            pass  # quota tracking must never break a call


def _to_int(v: Any) -> Optional[int]:
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- recording

def parse_headers(headers: Any) -> dict:
    """Pull the monthly request limit, remaining and reset out of response headers.
    Returns {} when the provider sent no rate-limit headers."""
    def g(name):
        try:
            return headers.get(name)
        except Exception:
            return None
    limit = _to_int(g("x-ratelimit-requests-limit"))
    remaining = _to_int(g("x-ratelimit-requests-remaining"))
    reset = _to_int(g("x-ratelimit-requests-reset"))
    if limit is None and remaining is None:
        return {}
    out = {"limit": limit, "remaining": remaining}
    if reset is not None:
        out["reset_s"] = reset
    return out


def record_response(slug: str, status: int, headers: Any) -> dict:
    """Persist what one response tells us: live header values (any status) and the
    local counter (billed statuses only). Returns the parsed live values."""
    live = parse_headers(headers)
    billed = is_billed(status)
    if not slug or not (live or billed):
        return live
    now = _now()

    def mutate(d: dict) -> None:
        rec = d.get(slug)
        if not isinstance(rec, dict) or rec.get("month") != _month(now):
            rec = {"month": _month(now), "count": 0}
        if billed:
            rec["count"] = int(rec.get("count", 0)) + 1
        if live:
            entry = {**live, "at": now.isoformat(timespec="seconds"), "month": _month(now)}
            if "reset_s" in live:
                entry["reset_at"] = (now + timedelta(seconds=live["reset_s"])).isoformat(timespec="seconds")
            rec["live"] = entry
        d[slug] = rec

    _update(mutate)
    return live


def record(slug: str) -> None:
    """Count one billed call with no header information (kept for compatibility)."""
    record_response(slug, 200, {})


def local_count(slug: str, data: Optional[dict] = None) -> int:
    rec = (data if data is not None else _load()).get(slug)
    if not isinstance(rec, dict) or rec.get("month") != _month():
        return 0
    return int(rec.get("count", 0))


def live_info(slug: str, data: Optional[dict] = None) -> Optional[dict]:
    """The stored header reading for slug if it is from the current month."""
    rec = (data if data is not None else _load()).get(slug)
    live = rec.get("live") if isinstance(rec, dict) else None
    if not isinstance(live, dict) or live.get("month") != _month():
        return None
    if live.get("remaining") is None:
        return None
    return live


# ---------------------------------------------------------------- estimate and guards

def estimate(api: dict, slug: str, data: Optional[dict] = None) -> dict:
    """Quota picture for one API.

    source is 'live' (provider headers, current month), 'local' (call counter
    against the catalog cap) or 'none' (no cap known). The dashboard snapshot is
    returned for reference only and is marked stale."""
    data = data if data is not None else _load()
    bp = api.get("basic_plan") or {}
    cat_cap = bp.get("monthly_cap")
    cat_cap = int(cat_cap) if isinstance(cat_cap, (int, float)) and not isinstance(cat_cap, bool) else None
    hard = bool(bp.get("hard_cap"))
    pct = api.get("dashboard_usage_pct") or 0
    local = local_count(slug, data)
    snap = {"snapshot_pct": pct, "snapshot_stale": True,
            "snapshot_used": math.ceil(cat_cap * float(pct) / 100.0) if cat_cap else None}
    live = live_info(slug, data)
    if live:
        limit = live.get("limit") if live.get("limit") is not None else cat_cap
        rem = int(live["remaining"])
        used = (limit - rem) if limit is not None else None
        return {"source": "live", "cap": limit, "hard": hard, "remaining": rem,
                "est_used": used, "local_calls": local, "live_at": live.get("at"),
                "live_reset_at": live.get("reset_at"), **snap}
    if cat_cap is None:
        return {"source": "none", "cap": None, "hard": hard, "remaining": None,
                "est_used": None, "local_calls": local, "live_at": None,
                "live_reset_at": None, **snap}
    return {"source": "local", "cap": cat_cap, "hard": hard,
            "remaining": max(cat_cap - local, 0), "est_used": local,
            "local_calls": local, "live_at": None, "live_reset_at": None, **snap}


def guard(api: dict, slug: str, data: Optional[dict] = None) -> Optional[tuple[str, str]]:
    """(code, message) when a call should be blocked unless force=true, else None.
    code is 'overage', 'floor' or 'hard_cap'."""
    charge = catalog.overage_charge(api)
    if charge:
        return ("overage", f"this plan has a charge beyond the free allowance: {charge}. "
                           f"The call could be billed. Pass force=true to proceed anyway.")
    q = estimate(api, slug, data)
    if q["source"] == "live" and q["remaining"] <= floor():
        return ("floor", f"live remaining quota is {q['remaining']} of {q['cap']} "
                         f"(as of {q['live_at']}), at or under the floor of {floor()}. "
                         f"Pass force=true to override.")
    if q["source"] == "local" and q["hard"] and q["cap"] is not None and q["est_used"] >= q["cap"]:
        return ("hard_cap", f"hard cap reached by local count: {q['est_used']}/{q['cap']} "
                            f"this month. Pass force=true to override.")
    return None


def note(api: dict, slug: str, data: Optional[dict] = None) -> str:
    q = estimate(api, slug, data)
    if q["remaining"] is None:
        return "cap unknown, no guard"
    src = "live" if q["source"] == "live" else "local estimate"
    return f"{q['remaining']} of {q['cap']} left this month ({src})"


def check(api: dict, slug: str) -> tuple[bool, str]:
    """(allowed, message) for callers that only want a yes/no."""
    g = guard(api, slug)
    if g:
        return False, g[1]
    return True, note(api, slug)

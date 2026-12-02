"""Catalog access for rapidapi-mcp: loading with mtime reload, status model,
search ranking, and atomic writes. No MCP or network imports, so the helper
scripts under tools/ can use it too.
"""
import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

STATUSES = ("active", "dead", "exhausted", "unverified", "not_rapidapi", "unsubscribed")
# Hidden from search and categories unless include_dead=True or asked for by name.
HIDDEN_BY_DEFAULT = ("dead", "unsubscribed")
STATUS_RANK = {"active": 0, "unverified": 1, "exhausted": 2, "not_rapidapi": 3,
               "unsubscribed": 4, "dead": 5}

DEFAULT_CATALOG = Path(os.path.expanduser("~")) / "Desktop" / "rapidapi_catalog.json"


def default_catalog_path() -> Path:
    return Path(os.environ.get("RAPIDAPI_CATALOG", str(DEFAULT_CATALOG)))


def effective_status(a: dict) -> str:
    """The status enum for an entry. Entries without a valid enum value (an
    unmigrated catalog, or a hand-added row) count as unverified."""
    s = a.get("status")
    return s if s in STATUSES else "unverified"


def is_rapidapi_host(host: Any) -> bool:
    return isinstance(host, str) and host.lower().endswith(".p.rapidapi.com")


# ---------------------------------------------------------------- loading

class Catalog:
    """Reads the catalog file and reloads it whenever its mtime changes."""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else default_catalog_path()
        self._lock = threading.Lock()
        self._mtime: Optional[int] = None
        self._apis: dict = {}
        self.error: Optional[str] = None

    def apis(self) -> dict:
        """Current catalog entries. On a missing or broken file, returns the last
        good copy (empty if none) and sets self.error."""
        with self._lock:
            try:
                mtime = self.path.stat().st_mtime_ns
            except FileNotFoundError:
                self._apis = {}
                self._mtime = None
                self.error = (f"catalog file not found at {self.path}. Set RAPIDAPI_CATALOG "
                              f"to the path of rapidapi_catalog.json, or create it there.")
                return self._apis
            except OSError as exc:
                self.error = f"catalog file not readable at {self.path}: {exc}"
                return self._apis
            if mtime != self._mtime:
                try:
                    with open(self.path, encoding="utf-8") as f:
                        data = json.load(f)
                    apis = data.get("apis", data) if isinstance(data, dict) else None
                    if not isinstance(apis, dict):
                        raise ValueError("expected a JSON object with an 'apis' dict")
                    self._apis = apis
                    self._mtime = mtime
                    self.error = None
                except Exception as exc:  # keep serving the last good copy
                    self.error = f"catalog at {self.path} could not be parsed: {exc}"
                    self._mtime = mtime
            return self._apis


# ---------------------------------------------------------------- search

def _tokens(query: str) -> list[str]:
    out = []
    for t in re.findall(r"[a-z0-9]+", (query or "").lower()):
        if len(t) > 3 and t.endswith("s"):  # jobs -> job, so it matches job and jobs
            t = t[:-1]
        out.append(t)
    return out


def _tier_text(slug: str, a: dict) -> dict:
    return {
        "name": " ".join(str(x) for x in (a.get("name"), slug, a.get("vendor"),
                                          a.get("display_name_dashboard")) if x).lower(),
        "search_for": str(a.get("search_for") or "").lower(),
        "category": str(a.get("category") or "").lower(),
        "notes": " ".join(str(a.get(k) or "") for k in ("notes", "note", "returns")).lower(),
    }


# points per token by where it matched (best tier wins): name > search_for > rest
_TIER_POINTS = {"name": 100, "search_for": 10, "category": 3, "notes": 1}


def match_score(slug: str, a: dict, tokens: list[str]) -> int:
    """0 when any token is missing (all tokens must appear, any order, in name,
    search_for, category or notes); otherwise the sum of each token's best tier."""
    if not tokens:
        return 1
    tiers = _tier_text(slug, a)
    total = 0
    for t in tokens:
        best = 0
        for tier, text in tiers.items():
            if t in text:
                best = max(best, _TIER_POINTS[tier])
        if not best:
            return 0
        total += best
    return total


def wanted_statuses(status: str = "", include_dead: bool = False) -> Optional[set]:
    """Allowed status set, or None for no filtering. An explicit status filter
    (comma separated) wins over the default hiding."""
    want = {s.strip().lower() for s in (status or "").split(",") if s.strip()}
    if want:
        return want
    if include_dead:
        return None
    return set(STATUSES) - set(HIDDEN_BY_DEFAULT)


def search(apis: dict, query: str = "", category: str = "", status: str = "",
           include_dead: bool = False) -> list[tuple[str, dict]]:
    tokens = _tokens(query)
    cat = (category or "").lower().strip()
    allowed = wanted_statuses(status, include_dead)
    hits = []
    for slug, a in apis.items():
        if cat and str(a.get("category", "")).lower() != cat:
            continue
        st = effective_status(a)
        if allowed is not None and st not in allowed:
            continue
        score = match_score(slug, a, tokens)
        if not score:
            continue
        hits.append((-score, STATUS_RANK.get(st, 9), str(a.get("name") or slug).lower(), slug, a))
    hits.sort(key=lambda h: h[:4])
    return [(h[3], h[4]) for h in hits]


# ---------------------------------------------------------------- charges

def overage_charge(a: dict) -> Optional[str]:
    """The overage or bandwidth price text if the catalog records a real charge,
    else None. 'unknown', false, null and empty mean no known charge."""
    bp = a.get("basic_plan") or {}
    per_req = bp.get("overage_per_request")
    if per_req not in (None, False, "", "unknown"):
        return f"{per_req} per request over the plan"
    ov = bp.get("overage")
    if isinstance(ov, str) and ov.strip().lower() not in ("", "unknown", "none", "n/a", "false"):
        return ov.strip()
    return None


# ---------------------------------------------------------------- writes

def today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def backup_catalog(path: Path, tag: Optional[str] = None) -> Path:
    """Copy the catalog to <name>.bak-YYYYMMDD beside it (a time suffix is added
    if that name is taken). Never touches other backup files."""
    path = Path(path)
    stamp = tag or datetime.now().strftime("%Y%m%d")
    dest = path.with_name(f"{path.name}.bak-{stamp}")
    if dest.exists():
        dest = path.with_name(f"{path.name}.bak-{stamp}-{datetime.now().strftime('%H%M%S')}")
    dest.write_bytes(path.read_bytes())
    return dest


def read_catalog_file(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_catalog_file(path: Path, data: dict) -> None:
    """Atomic write (temp file then replace), same layout as the harvest scripts."""
    path = Path(path)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)

"""Add the status model to the catalog: status, status_evidence, last_verified.

Idempotent: an entry that already has a valid status enum value is left alone,
so re-running never overwrites a later import or a manual correction. The old
free-text status ("DELISTED", "working Jul 2026") is kept in status_text.

Only EXISTING evidence is used: the catalog's own fields plus an optional local
file of dated live-call findings (tools/status_evidence.local.json, gitignored).
Anything with no evidence is `unverified`, which is not the same as inactive and
is never hidden.

Usage:
  python tools/migrate_status.py [--catalog PATH] [--evidence PATH] [--dry-run]
"""
import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import catalog  # noqa: E402

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

DEFAULT_EVIDENCE_FILE = Path(__file__).resolve().parent / "status_evidence.local.json"


def load_evidence(path) -> dict:
    """Optional local file of dated live-call findings:
    {"evidence": {slug: [status, evidence_text, last_verified]}}. It is gitignored
    because it names the owner's subscriptions; without it only the catalog's own
    fields are used."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: tuple(v) for k, v in data.get("evidence", {}).items()}


def _legacy_text(a: dict):
    if "status_text" in a:
        return a["status_text"]
    s = a.get("status")
    return s if s not in catalog.STATUSES else None


def _month_date(text: str):
    m = re.search(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(20\d\d)", text, re.I)
    if m:
        return f"{m.group(2)}-{MONTHS[m.group(1).lower()[:3]]:02d}"
    return None


def derive(slug: str, a: dict, evidence: dict):
    """(status, evidence, last_verified) from existing evidence."""
    host = a.get("host")
    if not catalog.is_rapidapi_host(host):
        return ("not_rapidapi", f"host '{host}' is not a *.p.rapidapi.com gateway host", None)
    if slug in evidence:
        return evidence[slug]
    legacy = _legacy_text(a)
    notes = str(a.get("notes") or "")
    if legacy:
        low = str(legacy).lower()
        if any(w in low for w in ("delisted", "down", "timeout", "502", "522", "404", "not launched")):
            note = a.get("note")
            ev = f"catalog status '{legacy}'" + (f" ({note})" if note else "")
            return ("dead", ev, _month_date(str(legacy)) or a.get("_path_verified"))
        if "working" in low:
            d = _month_date(str(legacy))
            note = a.get("note")
            ev = f"catalog status '{legacy}'" + (f" ({note})" if note else "")
            return ("active", ev, d)
    m = re.search(r"DEAD VENDOR (20\d\d-\d\d-\d\d):\s*([^.]*)", notes)
    if m:
        return ("dead", f"catalog note 'DEAD VENDOR {m.group(1)}: {m.group(2).strip()}'", m.group(1))
    m = re.search(r"[Vv]erified working (20\d\d-\d\d-\d\d)", notes)
    if m:
        return ("active", f"catalog note: verified working {m.group(1)}", m.group(1))
    return ("unverified", "no dated live evidence in the catalog", None)


def migrate(apis: dict, evidence: dict = None) -> Counter:
    evidence = evidence or {}
    counts: Counter = Counter()
    for slug, a in apis.items():
        if a.get("status") in catalog.STATUSES:
            counts[a["status"]] += 1
            a.setdefault("status_evidence", None)
            a.setdefault("last_verified", None)
            continue
        legacy = _legacy_text(a)
        status, why, verified = derive(slug, a, evidence)
        if legacy is not None:
            a["status_text"] = legacy
        a["status"] = status
        a["status_evidence"] = why
        a["last_verified"] = verified
        counts[status] += 1
    return counts


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--catalog", default=str(catalog.default_catalog_path()))
    ap.add_argument("--evidence", default=str(DEFAULT_EVIDENCE_FILE),
                    help="local JSON of dated live-call findings (optional)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    path = Path(args.catalog)
    data = catalog.read_catalog_file(path)
    apis = data.get("apis", data)
    before = {s: (a.get("status"), a.get("status_evidence"), a.get("last_verified"))
              for s, a in apis.items()}
    counts = migrate(apis, load_evidence(args.evidence))
    after = {s: (a.get("status"), a.get("status_evidence"), a.get("last_verified"))
             for s, a in apis.items()}
    changed = sum(1 for s in apis if before[s] != after[s])
    if changed and not args.dry_run:
        bak = catalog.backup_catalog(path)
        catalog.write_catalog_file(path, data)
        print(f"backup: {bak}")
    print(f"entries: {len(apis)}  changed: {changed}{'  (dry run, nothing written)' if args.dry_run else ''}")
    for st in catalog.STATUSES:
        print(f"  {st}: {counts.get(st, 0)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

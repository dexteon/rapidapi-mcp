"""Import the RapidAPI billing export ("Subscriptions and usage") into the catalog.

Input (--file) is either JSON or pasted text.

JSON: a list (or {"subscriptions": [...]}) of rows. Each row may carry
  name, slug, host, plan, price_usd, limit, used
and needs at least one of name, slug or host.

Text: one subscription per line, columns split on tabs, pipes, commas or runs of
2+ spaces. A header line (api / name / plan / price / limit / used) is used to
map columns; without one the order is name, plan, price, limit, used.

For every row matched to a catalog entry (by host, slug, then name) the entry
gets status=active, plan_name, price_usd, quota_limit, quota_used and
last_verified. Entries absent from the export become status=unsubscribed ONLY
with --authoritative. Rows that match nothing are reported, and are looked up in
the 161-entry backup catalog; --restore-from-backup copies those entries back in.

The catalog is backed up (rapidapi_catalog.json.bak-YYYYMMDD) before any write.
--dry-run reports without writing.

Usage:
  python tools/import_subscriptions.py --file export.json [--authoritative]
         [--restore-from-backup] [--export-date YYYY-MM-DD] [--dry-run]
         [--catalog PATH] [--backup-catalog PATH]
"""
import argparse
import csv
import difflib
import json
import re
import sys
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import catalog  # noqa: E402

HEADER_WORDS = {
    "name": ("api", "name", "title", "subscription", "product"),
    "slug": ("slug", "id"),
    "host": ("host", "domain", "url"),
    "plan": ("plan", "tier", "plan name"),
    "price_usd": ("price", "cost", "amount", "monthly", "fee"),
    "limit": ("limit", "quota", "allowance", "included", "requests", "cap"),
    "used": ("used", "usage", "consumed", "calls"),
}


# ---------------------------------------------------------------- parsing

def _norm(s: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def parse_number(v: Any) -> Optional[float]:
    """'$9.99/mo' -> 9.99, '1,000' -> 1000, 'Free' -> 0, '' / 'n/a' -> None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().lower()
    if not s or s in ("-", "n/a", "na", "none", "unknown"):
        return None
    if s.startswith("free"):
        return 0.0
    m = re.search(r"-?\d[\d,]*\.?\d*", s)
    if not m:
        return None
    n = float(m.group(0).replace(",", ""))
    if re.search(r"\d\s*k\b", s):
        n *= 1000
    return n


def _int_or_unlimited(v: Any):
    if isinstance(v, str) and v.strip().lower() in ("unlimited", "no limit", "infinite"):
        return "unlimited"
    n = parse_number(v)
    return int(n) if n is not None else None


def normalize_row(raw: dict) -> dict:
    row = {k: raw.get(k) for k in ("name", "slug", "host", "plan", "price_usd", "limit", "used")}
    # tolerate alternate key names in JSON
    for alias, key in (("api", "name"), ("plan_name", "plan"), ("price", "price_usd"),
                       ("quota", "limit"), ("quota_limit", "limit"), ("usage", "used"),
                       ("quota_used", "used")):
        if row.get(key) is None and raw.get(alias) is not None:
            row[key] = raw[alias]
    row["price_usd"] = parse_number(row["price_usd"])
    row["limit"] = _int_or_unlimited(row["limit"])
    u = parse_number(row["used"])
    row["used"] = int(u) if u is not None else None
    if isinstance(row.get("host"), str):
        row["host"] = re.sub(r"^https?://", "", row["host"].strip()).split("/")[0].lower()
    return row


def parse_json_text(text: str) -> Optional[list]:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if isinstance(data, dict):
        for k in ("subscriptions", "apis", "rows", "items", "data"):
            if isinstance(data.get(k), list):
                data = data[k]
                break
    return data if isinstance(data, list) else None


def _split(line: str) -> list[str]:
    if "\t" in line:
        parts = line.split("\t")
    elif "|" in line:
        parts = line.strip().strip("|").split("|")
    elif re.search(r"\s{2,}", line.strip()):
        parts = re.split(r"\s{2,}", line.strip())
    else:
        parts = next(csv.reader([line]), [])  # quoted CSV, so "1,000" stays one cell
    return [p.strip() for p in parts]


def _map_header(cells: list[str]) -> Optional[dict]:
    mapping = {}
    for i, c in enumerate(cells):
        lc = c.lower().strip()
        for field, words in HEADER_WORDS.items():
            if field not in mapping.values() and any(lc == w or lc.startswith(w) for w in words):
                mapping[i] = field
                break
    return mapping if "name" in mapping.values() and len(mapping) >= 2 else None


def parse_text(text: str) -> tuple[list[dict], list[str]]:
    """Tolerant table parser. Returns (rows, skipped_lines)."""
    rows, skipped = [], []
    mapping: Optional[dict] = None
    default = {0: "name", 1: "plan", 2: "price_usd", 3: "limit", 4: "used"}
    for line in text.splitlines():
        if not line.strip() or set(line.strip()) <= set("-=+|: "):
            continue
        cells = _split(line)
        if mapping is None:
            hdr = _map_header(cells)
            if hdr:
                mapping = hdr
                continue
        m = mapping or default
        raw = {m[i]: c for i, c in enumerate(cells) if i in m}
        # a single "12 / 300" usage cell
        for k in ("used", "limit"):
            v = raw.get(k)
            if isinstance(v, str) and re.fullmatch(r"\s*[\d,]+\s*/\s*[\d,]+\s*", v):
                a, b = [x.strip() for x in v.split("/")]
                raw["used"], raw["limit"] = a, b
        if not (raw.get("name") or raw.get("slug") or raw.get("host")):
            skipped.append(line)
            continue
        rows.append(normalize_row(raw))
    return rows, skipped


def parse_input(text: str) -> tuple[list[dict], list[str]]:
    data = parse_json_text(text)
    if data is not None:
        rows, skipped = [], []
        for item in data:
            if isinstance(item, dict) and (item.get("name") or item.get("slug") or item.get("host")
                                           or item.get("api")):
                rows.append(normalize_row(item))
            else:
                skipped.append(json.dumps(item)[:120])
        return rows, skipped
    return parse_text(text)


# ---------------------------------------------------------------- matching

def match_row(row: dict, apis: dict) -> tuple[Optional[str], str]:
    """(slug_or_None, how). how is exact_host, exact_slug, exact_name, fuzzy,
    ambiguous or none."""
    host = (row.get("host") or "").lower()
    if host:
        hits = [s for s, a in apis.items() if str(a.get("host", "")).lower() == host]
        if len(hits) == 1:
            return hits[0], "exact_host"
        if len(hits) > 1:
            return None, "ambiguous"
    slug = row.get("slug")
    if slug and slug in apis:
        return slug, "exact_slug"
    names = [n for n in (row.get("name"), slug) if n]
    for n in names:
        key = _norm(n)
        hits = [s for s, a in apis.items()
                if key and key in (_norm(s), _norm(a.get("name")), _norm(a.get("display_name_dashboard")),
                                   _norm(a.get("slug")))]
        if len(hits) == 1:
            return hits[0], "exact_name"
        if len(hits) > 1:
            return None, "ambiguous"
    for n in names:
        key = _norm(n)
        if len(key) < 6:
            continue
        scored = []
        for s, a in apis.items():
            best = max(difflib.SequenceMatcher(None, key, _norm(x)).ratio()
                       for x in (s, a.get("name"), a.get("display_name_dashboard")) if x)
            scored.append((best, s))
        scored.sort(reverse=True)
        if scored and scored[0][0] >= 0.92 and (len(scored) < 2 or scored[1][0] < 0.85):
            return scored[0][1], "fuzzy"
    return None, "none"


# ---------------------------------------------------------------- apply

def apply_import(apis: dict, rows: list[dict], backup_apis: Optional[dict] = None, *,
                 authoritative: bool = False, restore: bool = False,
                 export_date: Optional[str] = None, allow_unmatched: bool = False) -> dict:
    """Mutates apis. Returns a report dict."""
    date = export_date or catalog.today()
    report = {"matched": [], "fuzzy": [], "unmatched": [], "restored": [],
              "restorable": [], "unsubscribed": [], "paid_plans": [], "refused": None}
    pending = []  # (slug, row, how)
    unmatched_rows = []
    for row in rows:
        slug, how = match_row(row, apis)
        if slug:
            pending.append((slug, row, how))
        else:
            unmatched_rows.append((row, how))

    for row, how in unmatched_rows:
        label = row.get("name") or row.get("slug") or row.get("host")
        b_slug = None
        if backup_apis:
            b_slug, _ = match_row(row, backup_apis)
        if b_slug and b_slug not in apis:
            if restore:
                apis[b_slug] = json.loads(json.dumps(backup_apis[b_slug]))
                pending.append((b_slug, row, "restored_from_backup"))
                report["restored"].append({"row": label, "slug": b_slug})
                continue
            report["restorable"].append({"row": label, "slug": b_slug,
                                         "host": backup_apis[b_slug].get("host")})
        report["unmatched"].append({"row": label, "reason": how})

    if authoritative and report["unmatched"] and not allow_unmatched:
        report["refused"] = ("--authoritative refused: some export rows matched no catalog entry, so "
                             "marking the rest unsubscribed could be wrong. Restore them "
                             "(--restore-from-backup), fix the names, or pass --allow-unmatched.")
        return report

    seen = set()
    for slug, row, how in pending:
        a = apis[slug]
        seen.add(slug)
        if "status" in a and a["status"] != "active":
            a["status_prev"] = a["status"]
        a["status"] = "active"
        a["status_evidence"] = f"listed in the RapidAPI billing export dated {date}"
        a["last_verified"] = date
        if row.get("plan") is not None:
            a["plan_name"] = row["plan"]
        if row.get("price_usd") is not None:
            a["price_usd"] = row["price_usd"]
        if row.get("limit") is not None:
            a["quota_limit"] = row["limit"]
        if row.get("used") is not None:
            a["quota_used"] = row["used"]
        (report["fuzzy"] if how == "fuzzy" else report["matched"]).append(
            {"slug": slug, "how": how, "plan": row.get("plan"), "price_usd": row.get("price_usd")})
        if row.get("price_usd"):
            report["paid_plans"].append(slug)

    if authoritative:
        for slug, a in apis.items():
            if slug in seen or a.get("status") in ("not_rapidapi", "unsubscribed"):
                continue
            a["status_prev"] = a.get("status")
            a["status"] = "unsubscribed"
            a["status_evidence"] = f"absent from the authoritative RapidAPI billing export dated {date}"
            a["last_verified"] = date
            report["unsubscribed"].append(slug)
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--file", required=True, help="JSON or pasted-text export")
    ap.add_argument("--catalog", default=str(catalog.default_catalog_path()))
    ap.add_argument("--backup-catalog", default=None,
                    help="the larger old catalog (default: <catalog>.backup)")
    ap.add_argument("--authoritative", action="store_true",
                    help="mark entries absent from the export as unsubscribed")
    ap.add_argument("--allow-unmatched", action="store_true",
                    help="with --authoritative, proceed even if some rows matched nothing")
    ap.add_argument("--restore-from-backup", action="store_true")
    ap.add_argument("--export-date", default=None, help="YYYY-MM-DD of the export (default today)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    path = Path(args.catalog)
    text = Path(args.file).read_text(encoding="utf-8-sig")
    rows, skipped = parse_input(text)
    data = catalog.read_catalog_file(path)
    apis = data.get("apis", data)
    bpath = Path(args.backup_catalog) if args.backup_catalog else path.with_name(path.name + ".backup")
    backup_apis = None
    if bpath.exists():
        b = catalog.read_catalog_file(bpath)
        backup_apis = b.get("apis", b)
    report = apply_import(apis, rows, backup_apis, authoritative=args.authoritative,
                          restore=args.restore_from_backup, export_date=args.export_date,
                          allow_unmatched=args.allow_unmatched)
    print(f"rows parsed: {len(rows)}  skipped lines: {len(skipped)}")
    for k in ("matched", "fuzzy", "restored", "restorable", "unmatched", "unsubscribed", "paid_plans"):
        print(f"  {k}: {len(report[k])}")
    for k in ("fuzzy", "restorable", "unmatched"):
        for item in report[k]:
            print(f"    {k}: {item}")
    if report["unsubscribed"]:
        print("    unsubscribed: " + ", ".join(report["unsubscribed"]))
    for line in skipped:
        print(f"    skipped: {line[:100]}")
    if report["restorable"] and not args.restore_from_backup:
        print("  Re-run with --restore-from-backup to add the restorable entries back.")
    if report["refused"]:
        print(report["refused"])
        return 2
    if args.dry_run:
        print("dry run, nothing written")
        return 0
    bak = catalog.backup_catalog(path)
    catalog.write_catalog_file(path, data)
    print(f"backup: {bak}\nwritten: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Reconcile the catalog with a full billing export after import_subscriptions.py.

Two jobs the importer does not do:
1. Keep the "dead" flag on entries that are still subscribed but whose provider
   was found dead (the importer marks every matched entry active).
2. Add a minimal catalog entry for each active subscription that has none, so
   the server can find and call it.

Usage: python tools/reconcile_export.py --export <full export json> [--catalog PATH]
The export is the JSON written by tools/fetch_subscriptions.py (key "subscriptions").
"""
import argparse
import collections
import json
import os
import shutil
import time

DEFAULT_CATALOG = os.environ.get("RAPIDAPI_CATALOG", os.path.join(os.path.expanduser("~"), "Desktop", "rapidapi_catalog.json"))


def reconcile(catalog: dict, subs: list, export_date: str) -> dict:
    apis = catalog["apis"]
    active = {s["host"]: s for s in subs if s.get("status") == "ACTIVE" and s.get("host")}
    kept_dead = 0
    for a in apis.values():
        if a.get("status") == "active" and a.get("status_prev") == "dead":
            a["status"] = "dead"
            note = f"still subscribed per billing export {export_date}"
            if note not in (a.get("status_evidence") or ""):
                a["status_evidence"] = ((a.get("status_evidence") or "") + " | " + note).strip(" |")
            kept_dead += 1
    hosts = {a.get("host") for a in apis.values()}
    added = 0
    for host, s in active.items():
        if host in hosts:
            continue
        slug = s.get("slug") or host.split(".")[0]
        key = slug if slug not in apis else slug + "-sub"
        lim = (s.get("limits") or [{}])[0]
        free = s.get("pricing") == "FREE"
        unlimited = bool(lim.get("unlimited"))
        apis[key] = {
            "name": s.get("name"),
            "slug": slug,
            "vendor": None,
            "host": host,
            "rapidapi_url": None,
            "category": "uncategorized",
            "basic_plan": {
                "monthly_cap": None if unlimited else lim.get("amount"),
                "hard_cap": bool(free and not unlimited),
                "basic_price_usd": s.get("price_usd") or 0,
                "overage": None if free else "freemium plan, overage price not recorded",
                "rate_limit": None,
            },
            "endpoints": [],
            "search_for": s.get("name"),
            "returns": None,
            "notes": f"Added from the billing export {export_date}. Endpoints not documented yet: see the API page on RapidAPI.",
            "status": "active",
            "status_evidence": f"billing export {export_date}",
            "last_verified": export_date,
            "plan_name": s.get("plan"),
            "price_usd": s.get("price_usd") or 0,
            "quota_limit": "unlimited" if unlimited else lim.get("amount"),
            "quota_used": ((s.get("usage") or [{}])[0]).get("used") or 0,
        }
        added += 1
    counts = dict(collections.Counter(a.get("status") for a in apis.values()))
    return {"kept_dead": kept_dead, "added": added, "entries": len(apis), "by_status": counts}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--export", required=True)
    ap.add_argument("--catalog", default=DEFAULT_CATALOG)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    with open(a.export, encoding="utf-8") as f:
        exp = json.load(f)
    subs = exp["subscriptions"] if isinstance(exp, dict) else exp
    export_date = (exp.get("exported_at") or "")[:10] if isinstance(exp, dict) else ""
    export_date = export_date or time.strftime("%Y-%m-%d")
    with open(a.catalog, encoding="utf-8") as f:
        catalog = json.load(f)
    result = reconcile(catalog, subs, export_date)
    print(json.dumps(result))
    if a.dry_run:
        return 0
    shutil.copy2(a.catalog, a.catalog + ".bak-reconcile-" + time.strftime("%Y%m%d-%H%M%S"))
    tmp = a.catalog + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(catalog, f, indent=2, ensure_ascii=False)
    os.replace(tmp, a.catalog)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

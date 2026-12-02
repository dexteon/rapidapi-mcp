"""Pull the account's RapidAPI subscriptions from the website's own data call.

RapidAPI has no key-based API that lists subscriptions. The billing page
(Subscriptions and Usage) reads them from POST /gateway/graphql, authorised by
the website login cookie plus two headers:
  csrf-token   from GET /gateway/csrf  (JSON key "csrfToken")
  x-entity-id  from the cookie "rapidapi-context-id"
Without those two headers the nested fields come back 403.

So this script needs a browser profile that is signed in to rapidapi.com. It
opens that profile headless, runs the same call inside the page, and writes the
result as JSON. It never reads cookie files and never prints a token.

Usage:
  python tools/fetch_subscriptions.py --profile <user-data-dir> [--out FILE] [--apply]
  --apply runs import_subscriptions.py (authoritative, restore from backup) and
          reconcile_export.py on the result.
Exit codes: 0 ok, 2 profile not signed in, 3 profile busy, 1 other failure.
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
BILLING_URL = "https://rapidapi.com/developer/billing/subscriptions-and-usage"
DEFAULT_OUT_DIR = Path(os.environ.get("RAPIDAPI_EXPORT_DIR", r"D:\DexProjects\rapidapi-mcp\exports"))

QUERY = """query subs { getApiSubscriptions(input: { statuses: [], limit: -1 }) { count rows {
  id status createdAt canceledAt
  api { id name title slugifiedName }
  billingPlanVersion { name period price pricing currency
    billinglimits { period amount limitType unlimited billingitem { name } }
    billingPlan { name } }
  usages { mostUsagePercentage usageByBillingItem { name quota usage period } }
} } }"""

# Runs inside the page. Returns plain data only: no cookie values, no tokens.
PAGE_JS = """
async (query) => {
  const ck = Object.fromEntries(document.cookie.split(';').map(c => {
    const i = c.indexOf('='); return [c.slice(0, i).trim(), c.slice(i + 1)]; }));
  const csrfRes = await fetch('/gateway/csrf', { credentials: 'include' });
  if (!csrfRes.ok) return { error: 'csrf ' + csrfRes.status };
  const csrf = (await csrfRes.json()).csrfToken;
  const res = await fetch('/gateway/graphql', {
    method: 'POST', credentials: 'include',
    headers: { 'content-type': 'application/json', 'csrf-token': csrf,
               'x-entity-id': ck['rapidapi-context-id'] || '' },
    body: JSON.stringify({ operationName: 'subs', query, variables: {} }) });
  const j = await res.json();
  const rows = (j.data && j.data.getApiSubscriptions && j.data.getApiSubscriptions.rows) || [];
  return { http: res.status, errors: (j.errors || []).map(e => String(e.message).slice(0, 80)), rows };
}
"""


def shape(rows: list) -> list:
    out = []
    for x in rows:
        api = x.get("api") or {}
        b = x.get("billingPlanVersion") or {}
        slug = api.get("slugifiedName")
        out.append({
            "name": api.get("title") or api.get("name"),
            "api_name": api.get("name"),
            "slug": slug,
            "host": f"{slug}.p.rapidapi.com" if slug else None,
            "api_id": api.get("id"),
            "status": x.get("status"),
            "plan": (b.get("billingPlan") or {}).get("name") or b.get("name"),
            "price_usd": b.get("price"),
            "pricing": b.get("pricing"),
            "period": b.get("period"),
            "limits": [{"item": (l.get("billingitem") or {}).get("name"), "amount": l.get("amount"),
                        "unlimited": l.get("unlimited"), "period": l.get("period"), "type": l.get("limitType")}
                       for l in (b.get("billinglimits") or [])],
            "usage": [{"item": i.get("name"), "quota": i.get("quota"), "used": i.get("usage"), "period": i.get("period")}
                      for i in ((x.get("usages") or {}).get("usageByBillingItem") or [])],
            "usage_pct": (x.get("usages") or {}).get("mostUsagePercentage"),
            "subscribed": (x.get("createdAt") or "")[:10],
            "canceled": (x.get("canceledAt") or "")[:10] or None,
        })
    return out


def to_import_rows(subs: list) -> list:
    rows = []
    for s in subs:
        if s.get("status") != "ACTIVE":
            continue
        lim = (s.get("limits") or [{}])[0]
        used = ((s.get("usage") or [{}])[0]).get("used") or 0
        rows.append({"name": s["name"], "slug": s["slug"], "host": s["host"], "plan": s["plan"],
                     "price_usd": s.get("price_usd") or 0,
                     "limit": "unlimited" if lim.get("unlimited") else lim.get("amount"), "used": used})
    return rows


def fetch(profile: str, headed: bool = False, timeout_s: int = 60) -> dict:
    lock = Path(profile) / "lockfile"
    if lock.exists():
        try:
            with open(lock, "a"):
                pass
        except OSError:
            return {"ok": False, "code": 3, "error": "profile is open in another Chrome"}
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            profile, channel="chrome", headless=not headed,
            args=["--disable-blink-features=AutomationControlled"])
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(BILLING_URL, wait_until="domcontentloaded", timeout=timeout_s * 1000)
            page.wait_for_timeout(4000)
            if "/auth/login" in page.url:
                return {"ok": False, "code": 2, "error": "profile is not signed in to rapidapi.com"}
            res = page.evaluate(PAGE_JS, QUERY)
        finally:
            ctx.close()
    if res.get("error") or res.get("http") != 200:
        return {"ok": False, "code": 1, "error": res.get("error") or f"http {res.get('http')}"}
    if res.get("errors") and not any((r.get("api") or {}).get("id") for r in res["rows"]):
        return {"ok": False, "code": 1, "error": "graphql: " + "; ".join(res["errors"][:2])}
    return {"ok": True, "code": 0, "rows": res["rows"]}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--profile", required=True, help="Chrome user-data-dir signed in to rapidapi.com")
    ap.add_argument("--out")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--apply", action="store_true", help="import into the catalog and reconcile")
    a = ap.parse_args()
    r = fetch(a.profile, headed=a.headed)
    if not r["ok"]:
        print(json.dumps({"ok": False, "error": r["error"]}))
        return r["code"]
    subs = shape(r["rows"])
    out = Path(a.out) if a.out else DEFAULT_OUT_DIR / f"rapidapi_subscriptions_{time.strftime('%Y%m%d')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {"exported_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "count": len(subs), "subscriptions": subs}
    out.write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")
    active = [s for s in subs if s["status"] == "ACTIVE"]
    summary = {"ok": True, "file": str(out), "total": len(subs), "active": len(active),
               "paid": sum(1 for s in active if (s.get("price_usd") or 0) > 0)}
    if a.apply:
        imp = out.with_suffix(".import.json")
        imp.write_text(json.dumps(to_import_rows(subs), indent=1, ensure_ascii=False), encoding="utf-8")
        for cmd in ([sys.executable, str(HERE / "import_subscriptions.py"), "--file", str(imp), "--authoritative",
                     "--restore-from-backup", "--allow-unmatched"],
                    [sys.executable, str(HERE / "reconcile_export.py"), "--export", str(out)]):
            rc = subprocess.call(cmd, stdout=subprocess.DEVNULL)
            summary[Path(cmd[1]).stem + "_exit"] = rc
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Status model, search ranking, categories, catalog reload, migration."""
import json
import os

import pytest

import catalog
import migrate_status
import server
from conftest import api


def _cat(cat):
    pairs = [
        api("Linkedin Jobs API", status="active", category="jobs", search_for="Search LinkedIn job postings"),
        api("Job Board", status="unverified", category="jobs", notes="aggregates linkedin and indeed jobs"),
        api("Old Jobs", status="dead", category="jobs", search_for="linkedin jobs scraper"),
        api("Weather", status="unverified", category="tools", search_for="forecast"),
        api("Remote OK", host="remoteok.com", status="not_rapidapi", category="jobs", search_for="remote jobs"),
        api("Spent", status="exhausted", category="tools", search_for="linkedin jobs"),
        api("Gone", status="unsubscribed", category="tools", search_for="linkedin jobs"),
    ]
    cat(dict(pairs))
    return [s for s, _ in pairs]


def slugs(out):
    return [r["slug"] for r in out]


def test_default_hides_only_dead_and_unsubscribed(cat):
    _cat(cat)
    out = server.rapidapi_search(limit=50)
    st = {r["status"] for r in out}
    assert "dead" not in st and "unsubscribed" not in st
    assert {"active", "unverified", "exhausted", "not_rapidapi"} <= st


def test_unverified_is_never_hidden(cat):
    _cat(cat)
    assert "weather" in slugs(server.rapidapi_search("weather"))


def test_include_dead_shows_dead(cat):
    _cat(cat)
    out = server.rapidapi_search("linkedin", include_dead=True, limit=50)
    assert "old-jobs" in slugs(out)


def test_status_filter_overrides_default_hiding(cat):
    _cat(cat)
    assert slugs(server.rapidapi_search(status="dead")) == ["old-jobs"]
    both = slugs(server.rapidapi_search(status="active,unverified", limit=50))
    assert set(both) == {"linkedin-jobs-api", "job-board", "weather"}


def test_summary_has_status_and_label_for_not_rapidapi(cat):
    _cat(cat)
    row = [r for r in server.rapidapi_search("remote") if r["slug"] == "remote-ok"][0]
    assert row["status"] == "not_rapidapi" and row["callable"] is False
    assert "not callable through this server" in row["note"]
    assert "last_verified" in row


def test_all_tokens_required_any_order(cat):
    _cat(cat)
    assert "linkedin-jobs-api" in slugs(server.rapidapi_search("jobs linkedin"))
    assert server.rapidapi_search("linkedin weather") == []


def test_linkedin_jobs_ranking_name_then_search_for_then_notes(cat):
    _cat(cat)
    out = slugs(server.rapidapi_search("linkedin jobs"))
    # name+search_for match first; notes-only match (job-board) after it
    assert out.index("linkedin-jobs-api") < out.index("job-board")
    # active before unverified is a tiebreaker only; the notes match still ranks below
    assert out[0] == "linkedin-jobs-api"


def test_status_breaks_ties_active_first(cat):
    cat(dict([api("Alpha Tool", status="unverified", search_for="x"),
              api("Beta Tool", status="active", search_for="x")]))
    assert slugs(server.rapidapi_search("tool")) == ["beta-tool", "alpha-tool"]


def test_limit_respected(cat):
    _cat(cat)
    assert len(server.rapidapi_search(limit=2)) == 2


def test_categories_hide_dead_and_count_statuses(cat):
    _cat(cat)
    out = server.rapidapi_categories()
    assert out["total_apis"] == 7
    assert out["status_counts"]["dead"] == 1
    assert out["categories"]["jobs"] == 3  # linkedin, job board, remote ok
    assert server.rapidapi_categories(include_dead=True)["categories"]["jobs"] == 4


def test_unmigrated_entry_counts_as_unverified(cat):
    cat({"x": {"name": "X", "host": "x.p.rapidapi.com", "category": "c"}})
    assert server.rapidapi_search("x")[0]["status"] == "unverified"


def test_describe_shows_status_and_stale_snapshot(cat):
    cat(dict([api("Dated", status="active", last_verified="2026-12-01", dashboard_usage_pct=50)]))
    d = server.rapidapi_describe("dated")
    assert d["status"] == "active" and d["last_verified"] == "2026-12-01"
    assert "stale" in d["usage_pct_stale"] or "May 2026" in d["usage_pct_stale"]


# ---- catalog reload and missing file

def test_catalog_reloads_when_mtime_changes(cat):
    cat(dict([api("One")]))
    assert slugs(server.rapidapi_search()) == ["one"]
    cat(dict([api("One"), api("Two")]))
    assert set(slugs(server.rapidapi_search())) == {"one", "two"}


def test_missing_catalog_gives_clear_message(cat):
    out = server.rapidapi_search("x")
    assert out[0]["ok"] is False
    assert "catalog file not found" in out[0]["error"] and "RAPIDAPI_CATALOG" in out[0]["error"]
    assert "not found" in server.rapidapi_describe("a")["error"]


def test_broken_catalog_keeps_last_good(cat):
    p = cat(dict([api("One")]))
    server.rapidapi_search()
    p.write_text("{not json", encoding="utf-8")
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 20_000_000))
    assert slugs(server.rapidapi_search()) == ["one"]
    assert "could not be parsed" in server.CATALOG.error


# ---- migration

def _legacy():
    return {
        "a": {"host": "a.p.rapidapi.com", "status": "DELISTED", "_path_verified": "2026-06-07"},
        "b": {"host": "b.p.rapidapi.com", "status": "down 502 Jul 2026", "note": "origin unreachable"},
        "c": {"host": "c.p.rapidapi.com", "status": "working Jul 2026"},
        "d": {"host": "d.p.rapidapi.com", "status": "not launched"},
        "e": {"host": "e.com"},
        "f": {"host": "f.p.rapidapi.com", "notes": "DEAD VENDOR 2026-11-09: gone"},
        "g": {"host": "g.p.rapidapi.com"},
        "chatgpt-42": {"host": "chatgpt-42.p.rapidapi.com", "notes": "DEAD VENDOR 2026-11-09: junk"},
    }


def test_migration_statuses_and_evidence():
    apis = _legacy()
    evidence = {"chatgpt-42": ("active", "live call 2026-12-01", "2026-12-01")}
    counts = migrate_status.migrate(apis, evidence)
    assert apis["a"]["status"] == "dead" and apis["a"]["last_verified"] == "2026-06-07"
    assert apis["a"]["status_text"] == "DELISTED" and "DELISTED" in apis["a"]["status_evidence"]
    assert apis["b"]["status"] == "dead" and apis["b"]["last_verified"] == "2026-07"
    assert apis["c"]["status"] == "active" and apis["c"]["last_verified"] == "2026-07"
    assert apis["d"]["status"] == "dead"
    assert apis["e"]["status"] == "not_rapidapi"
    assert apis["f"]["status"] == "dead" and apis["f"]["last_verified"] == "2026-11-09"
    assert apis["g"]["status"] == "unverified" and apis["g"]["last_verified"] is None
    assert apis["chatgpt-42"]["status"] == "active"
    assert apis["chatgpt-42"]["last_verified"] == "2026-12-01"
    assert counts["dead"] == 4 and counts["unverified"] == 1


def test_migration_is_idempotent_and_keeps_later_edits():
    apis = _legacy()
    migrate_status.migrate(apis)
    apis["g"]["status"] = "active"
    apis["g"]["status_evidence"] = "billing export"
    snap = json.dumps(apis, sort_keys=True)
    migrate_status.migrate(apis)
    assert json.dumps(apis, sort_keys=True) == snap


def test_migration_script_backs_up_then_rewrites(tmp_path, monkeypatch, capsys):
    p = tmp_path / "rapidapi_catalog.json"
    p.write_text(json.dumps({"apis": _legacy()}), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["migrate_status.py", "--catalog", str(p)])
    assert migrate_status.main() == 0
    assert list(tmp_path.glob("rapidapi_catalog.json.bak-*"))
    assert "dead: 4" in capsys.readouterr().out
    n_baks = len(list(tmp_path.glob("*.bak-*")))
    assert migrate_status.main() == 0  # second run changes nothing, makes no new backup
    assert len(list(tmp_path.glob("*.bak-*"))) == n_baks


def test_overage_charge_detection():
    assert catalog.overage_charge({"basic_plan": {"overage": "$0.005/request above 500"}}).startswith("$0.005")
    assert catalog.overage_charge({"basic_plan": {"overage_per_request": "$0.10"}})
    for none in (None, False, "unknown", ""):
        assert catalog.overage_charge({"basic_plan": {"overage": none}}) is None

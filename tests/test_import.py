"""Subscription import script, tested with a made-up export (no real data)."""
import json

import pytest

import import_subscriptions as imp
from conftest import api


def catalog_apis():
    return dict([
        api("Alpha Jobs", host="alpha-jobs.p.rapidapi.com", status="unverified"),
        api("Beta Search", host="beta.p.rapidapi.com", status="active"),
        api("Gamma Dead", status="dead", status_evidence="DELISTED"),
        api("Delta Free", host="delta-free-api.p.rapidapi.com", status="unverified"),
        api("Direct Api", host="api.example.com", status="not_rapidapi"),
    ])


def backup_apis():
    d = catalog_apis()
    d.update(dict([api("Omega Old", host="omega-old.p.rapidapi.com", status="unverified")]))
    return d


JSON_EXPORT = json.dumps([
    {"name": "Alpha Jobs", "plan": "Basic", "price_usd": 0, "limit": 200, "used": 12},
    {"slug": "beta-search", "plan": "Pro", "price_usd": "$9.99/mo", "limit": "1,000", "used": "40"},
    {"host": "https://delta-free-api.p.rapidapi.com/", "plan": "Free", "limit": "Unlimited"},
])


def test_parse_json_rows_normalised():
    rows, skipped = imp.parse_input(JSON_EXPORT)
    assert skipped == [] and len(rows) == 3
    assert rows[1]["price_usd"] == 9.99 and rows[1]["limit"] == 1000 and rows[1]["used"] == 40
    assert rows[2]["host"] == "delta-free-api.p.rapidapi.com" and rows[2]["limit"] == "unlimited"


def test_parse_json_wrapped_dict():
    rows, _ = imp.parse_input(json.dumps({"subscriptions": [{"name": "X", "plan": "Basic"}]}))
    assert rows[0]["name"] == "X"


def test_parse_pipe_table_with_header():
    text = ("| API | Plan | Price | Requests | Used |\n|---|---|---|---|---|\n"
            "| Alpha Jobs | Basic | $0.00 | 200 | 12 |\n| Beta Search | Pro | $9.99/mo | 1,000 | 40 |\n")
    rows, _ = imp.parse_input(text)
    assert [r["name"] for r in rows] == ["Alpha Jobs", "Beta Search"]
    assert rows[0]["price_usd"] == 0 and rows[1]["limit"] == 1000 and rows[1]["used"] == 40


def test_parse_tab_and_space_tables_without_header():
    rows, _ = imp.parse_input("Alpha Jobs\tBasic\tFree\t200\t12\n")
    assert rows[0]["plan"] == "Basic" and rows[0]["price_usd"] == 0 and rows[0]["used"] == 12
    rows, _ = imp.parse_input("Beta Search    Pro    $9.99    1000    40\n")
    assert rows[0]["name"] == "Beta Search" and rows[0]["limit"] == 1000


def test_parse_used_over_limit_cell():
    rows, _ = imp.parse_input("API\tPlan\tUsage\nAlpha Jobs\tBasic\t12 / 200\n")
    assert rows[0]["used"] == 12 and rows[0]["limit"] == 200


def test_parse_csv_with_quoted_thousands():
    rows, _ = imp.parse_input('name,plan,price,limit,used\nAlpha Jobs,Basic,0,"1,000",5\n')
    assert rows[0]["limit"] == 1000 and rows[0]["used"] == 5


def test_matching_by_host_slug_and_name():
    apis = catalog_apis()
    assert imp.match_row({"host": "alpha-jobs.p.rapidapi.com"}, apis) == ("alpha-jobs", "exact_host")
    assert imp.match_row({"slug": "beta-search"}, apis) == ("beta-search", "exact_slug")
    assert imp.match_row({"name": "ALPHA  jobs"}, apis) == ("alpha-jobs", "exact_name")
    assert imp.match_row({"name": "Totally Unknown"}, apis)[0] is None


def test_apply_sets_fields_without_touching_absent_entries():
    apis = catalog_apis()
    rows, _ = imp.parse_input(JSON_EXPORT)
    rep = imp.apply_import(apis, rows, export_date="2026-12-02")
    a = apis["alpha-jobs"]
    assert (a["status"], a["plan_name"], a["price_usd"], a["quota_limit"], a["quota_used"],
            a["last_verified"]) == ("active", "Basic", 0.0, 200, 12, "2026-12-02")
    assert apis["beta-search"]["price_usd"] == 9.99 and rep["paid_plans"] == ["beta-search"]
    assert apis["gamma-dead"]["status"] == "dead"          # not authoritative: untouched
    assert rep["unsubscribed"] == []


def test_authoritative_marks_absent_but_keeps_not_rapidapi():
    apis = catalog_apis()
    rows, _ = imp.parse_input(JSON_EXPORT)
    rep = imp.apply_import(apis, rows, authoritative=True, export_date="2026-12-02")
    assert apis["gamma-dead"]["status"] == "unsubscribed"
    assert apis["gamma-dead"]["status_prev"] == "dead"
    assert apis["direct-api"]["status"] == "not_rapidapi"
    assert rep["unsubscribed"] == ["gamma-dead"]


def test_unmatched_rows_reported_and_restorable_from_backup():
    apis = catalog_apis()
    rows, _ = imp.parse_input(json.dumps([{"name": "Alpha Jobs"}, {"name": "Omega Old", "plan": "Basic"},
                                          {"name": "Mystery Thing"}]))
    rep = imp.apply_import(apis, rows, backup_apis(), export_date="2026-12-02")
    assert {u["row"] for u in rep["unmatched"]} == {"Omega Old", "Mystery Thing"}
    assert [r["slug"] for r in rep["restorable"]] == ["omega-old"]
    assert "omega-old" not in apis


def test_restore_from_backup_adds_entry_active():
    apis = catalog_apis()
    rows, _ = imp.parse_input(json.dumps([{"name": "Omega Old", "plan": "Basic", "limit": 50}]))
    rep = imp.apply_import(apis, rows, backup_apis(), restore=True, export_date="2026-12-02")
    assert apis["omega-old"]["status"] == "active" and apis["omega-old"]["quota_limit"] == 50
    assert rep["restored"] == [{"row": "Omega Old", "slug": "omega-old"}]
    assert rep["unmatched"] == []


def test_authoritative_refuses_when_rows_unmatched():
    apis = catalog_apis()
    rows, _ = imp.parse_input(json.dumps([{"name": "Alpha Jobs"}, {"name": "Mystery Thing"}]))
    rep = imp.apply_import(apis, rows, authoritative=True)
    assert rep["refused"] and "--authoritative refused" in rep["refused"]
    assert apis["gamma-dead"]["status"] == "dead" and apis["alpha-jobs"]["status"] == "unverified"
    rep = imp.apply_import(apis, rows, authoritative=True, allow_unmatched=True)
    assert rep["refused"] is None and apis["gamma-dead"]["status"] == "unsubscribed"


def test_cli_backs_up_before_writing_and_dry_run_writes_nothing(tmp_path, monkeypatch, capsys):
    cat = tmp_path / "rapidapi_catalog.json"
    cat.write_text(json.dumps({"apis": catalog_apis()}))
    (tmp_path / "rapidapi_catalog.json.backup").write_text(json.dumps({"apis": backup_apis()}))
    exp = tmp_path / "export.json"
    exp.write_text(JSON_EXPORT)
    before = cat.read_text()
    monkeypatch.setattr("sys.argv", ["i", "--file", str(exp), "--catalog", str(cat), "--dry-run"])
    assert imp.main() == 0
    assert cat.read_text() == before and not list(tmp_path.glob("*.bak-*"))
    monkeypatch.setattr("sys.argv", ["i", "--file", str(exp), "--catalog", str(cat),
                                     "--authoritative", "--export-date", "2026-12-02"])
    assert imp.main() == 0
    baks = list(tmp_path.glob("rapidapi_catalog.json.bak-*"))
    assert len(baks) == 1 and baks[0].read_text() == before
    after = json.loads(cat.read_text())["apis"]
    assert after["alpha-jobs"]["status"] == "active" and after["gamma-dead"]["status"] == "unsubscribed"
    assert "unsubscribed: 1" in capsys.readouterr().out

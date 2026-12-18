"""Alert on newly seen unmapped statuses, destinations and pages (state/unmapped_seen.json)."""

import json
from datetime import datetime, timezone

from visa_pipeline.alerts import (
    REPORT_CAP, capped, collect_unmapped, diff_unmapped, load_unmapped_seen, save_unmapped_seen,
    track_unmapped,
)
from visa_pipeline.extract_main import ParseResult
from visa_pipeline.run import run

CODES = ["AD", "AE", "AF", "AG", "AL", "AM", "AO", "AR", "AT", "AU"]


def _record(code):
    return {"passport": "DE", "destination": code, "destination_name": code, "area": None,
            "status": "visa_required", "alternative_statuses": [], "allowed_stay_days": None,
            "allowed_stay_raw": None, "notes": None, "is_territory_or_restricted": False,
            "source_url": "", "source_revision": "100"}


def _env(tmp_path, unmapped_pages=()):
    state_dir, data_dir, out_dir = tmp_path / "state", tmp_path / "data", tmp_path / "out"
    state_dir.mkdir()
    pages = [{"title": "DE page", "passport": "DE"}]
    pages += [{"title": t, "passport": None, "reason": "title does not match pattern"}
              for t in unmapped_pages]
    (state_dir / "pages.json").write_text(json.dumps({
        "fetched_at": datetime.now(timezone.utc).isoformat(), "pages": pages}))
    (data_dir / "passports").mkdir(parents=True)
    (data_dir / "passports" / "DE.json").write_text(json.dumps({
        "schema_version": "1.0.0", "passport": "DE", "source_title": "DE page",
        "source_url": "", "source_revision": "100", "source_timestamp": "2024-01-01T00:00:00Z",
        "generated_at": "2024-01-01T00:00:00Z", "license": "", "attribution": "",
        "records": [_record(c) for c in CODES]}))
    return data_dir, state_dir, out_dir


def _run(env, revid, statuses=(), destinations=(), **kwargs):
    """One weekly run; a new revid makes the page be reparsed (records stay identical)."""
    data_dir, state_dir, out_dir = env

    class Client:
        def revisions(self, titles):
            return {t: {"revid": revid, "timestamp": "2024-01-01T00:00:00Z"} for t in titles}

        def page_wikitext(self, title):
            return "== T ==", revid

    def parse_page(wikitext, *, passport, title, revid, transclusions):
        return ParseResult(
            records=[_record(c) for c in CODES],
            unmapped_statuses=[{"passport": passport, "destination_name": "X", "raw_status": s}
                               for s in statuses],
            unmapped_destinations=[{"passport": passport, "destination_name": d, "section": "s"}
                                   for d in destinations],
            warnings=[])

    code = run(data_dir=data_dir, state_dir=state_dir, out_dir=out_dir, parse_page=parse_page,
               client=Client(), refresh_pages=False,
               now=datetime(2026, 12, 1, tzinfo=timezone.utc), **kwargs)
    summary = json.loads((out_dir / "summary.json").read_text())
    return code, summary


def _seen(env):
    return json.loads((env[1] / "unmapped_seen.json").read_text())


EMPTY = {"statuses": [], "destinations": [], "pages": []}


def test_collect_normalises_and_dedupes():
    results = {
        "unmapped_statuses": [{"raw_status": " Foo  bar "}, {"raw_status": "Foo bar"}],
        "unmapped_destinations": [{"destination_name": "Atlantis"}, {"destination_name": "Atlantis"}],
        "pages_unmapped": [{"title": "P", "reason": "r"}],
    }
    assert collect_unmapped(results) == {
        "statuses": {"Foo bar"}, "destinations": {"Atlantis"}, "pages": {"P"}}


def test_diff_and_capped():
    cur = {"statuses": {"b", "a"}, "destinations": set(), "pages": {"p"}}
    seen = {"statuses": {"a"}, "destinations": set(), "pages": set()}
    assert diff_unmapped(cur, seen) == {"statuses": ["b"], "destinations": [], "pages": ["p"]}
    items, more = capped([str(i) for i in range(REPORT_CAP + 7)])
    assert len(items) == REPORT_CAP and more == 7
    assert capped(["a"]) == (["a"], 0)


def test_save_is_sorted_and_load_roundtrip(tmp_path):
    save_unmapped_seen(tmp_path, {"statuses": {"b", "a"}, "destinations": set(), "pages": {"z"}})
    assert json.loads((tmp_path / "unmapped_seen.json").read_text()) == {
        "statuses": ["a", "b"], "destinations": [], "pages": ["z"]}
    seen, corrupt = load_unmapped_seen(tmp_path)
    assert not corrupt and seen == {"statuses": {"a", "b"}, "destinations": set(), "pages": {"z"}}


def test_load_missing_and_corrupt(tmp_path):
    assert load_unmapped_seen(tmp_path) == (None, False)
    for bad in ("{not json", "[]", '{"statuses": "x"}', '{"statuses": [1]}'):
        (tmp_path / "unmapped_seen.json").write_text(bad)
        assert load_unmapped_seen(tmp_path) == (None, True), bad


def test_track_baseline_stores_without_alert(tmp_path):
    results = {"unmapped_statuses": [{"raw_status": "a"}], "unmapped_destinations": [],
               "pages_unmapped": []}
    assert track_unmapped(results, tmp_path, only=False) == EMPTY
    assert _seen_file(tmp_path)["statuses"] == ["a"]


def _seen_file(d):
    return json.loads((d / "unmapped_seen.json").read_text())


def test_track_only_run_without_file_does_not_baseline(tmp_path):
    results = {"unmapped_statuses": [{"raw_status": "a"}], "unmapped_destinations": [],
               "pages_unmapped": []}
    assert track_unmapped(results, tmp_path, only=True) == EMPTY
    assert not (tmp_path / "unmapped_seen.json").exists()


def test_track_only_run_adds_but_never_shrinks(tmp_path):
    save_unmapped_seen(tmp_path, {"statuses": {"a", "b"}, "destinations": set(), "pages": set()})
    results = {"unmapped_statuses": [{"raw_status": "c"}], "unmapped_destinations": [],
               "pages_unmapped": []}
    new = track_unmapped(results, tmp_path, only=True)
    assert new["statuses"] == ["c"]
    assert _seen_file(tmp_path)["statuses"] == ["a", "b", "c"]


def test_run_baseline_then_alert_once(tmp_path):
    env = _env(tmp_path, unmapped_pages=["Odd page"])
    code, summary = _run(env, 101, statuses=["Weird", "Weird"], destinations=["Atlantis"])
    assert code == 0 and summary["new_unmapped"] == EMPTY  # baseline: no alert
    assert _seen(env) == {"statuses": ["Weird"], "destinations": ["Atlantis"], "pages": ["Odd page"]}

    code, summary = _run(env, 102, statuses=["Weird", "Brand new"], destinations=["Atlantis"])
    assert summary["new_unmapped"] == {"statuses": ["Brand new"], "destinations": [], "pages": []}
    report = (env[2] / "report.md").read_text()
    assert "## New unmapped items" in report and "Brand new" in report
    assert report.index("## New unmapped items") < report.index("## Discovery")
    assert _seen(env)["statuses"] == ["Brand new", "Weird"]

    code, summary = _run(env, 103, statuses=["Brand new"])  # recurring item: silent
    assert summary["new_unmapped"] == EMPTY
    assert "## New unmapped items" not in (env[2] / "report.md").read_text()
    assert _seen(env)["statuses"] == ["Brand new", "Weird"]  # never shrinks


def test_run_corrupt_file_alerts_everything_and_is_not_overwritten(tmp_path):
    env = _env(tmp_path)
    (env[1] / "unmapped_seen.json").write_text("{broken")
    code, summary = _run(env, 101, statuses=["Weird"])
    assert summary["new_unmapped"]["statuses"] == ["Weird"]
    assert (env[1] / "unmapped_seen.json").read_text() == "{broken"


def test_report_caps_long_lists(tmp_path):
    env = _env(tmp_path)
    _run(env, 101)  # baseline (empty)
    many = [f"s{i:03d}" for i in range(REPORT_CAP + 5)]
    _, summary = _run(env, 102, statuses=many)
    assert len(summary["new_unmapped"]["statuses"]) == REPORT_CAP + 5  # summary keeps all
    top = (env[2] / "report.md").read_text().split("## Discovery")[0]
    assert "... and 5 more" in top and f"s{REPORT_CAP:03d}" not in top

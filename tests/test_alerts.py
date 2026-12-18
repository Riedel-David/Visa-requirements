"""Alert on newly seen unmapped statuses, destinations and pages (state/unmapped_seen.json)."""

import json
import re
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


def test_report_caps_long_lists(tmp_path):
    env = _env(tmp_path)
    _run(env, 101)  # baseline (empty)
    many = [f"s{i:03d}" for i in range(REPORT_CAP + 5)]
    _, summary = _run(env, 102, statuses=many)
    assert len(summary["new_unmapped"]["statuses"]) == REPORT_CAP + 5  # summary keeps all
    top = (env[2] / "report.md").read_text().split("## Discovery")[0]
    assert "... and 5 more" in top and f"s{REPORT_CAP:03d}" not in top


def _two_env(tmp_path):
    """DE and FR published at revision 100, stored revisions and markers all current."""
    from visa_pipeline.run import compute_parser_fingerprint
    state_dir, data_dir, out_dir = tmp_path / "state", tmp_path / "data", tmp_path / "out"
    state_dir.mkdir()
    (state_dir / "pages.json").write_text(json.dumps({
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "pages": [{"title": "DE page", "passport": "DE"}, {"title": "FR page", "passport": "FR"}]}))
    (state_dir / "revisions.json").write_text(json.dumps({
        "DE": {"revid": 100}, "FR": {"revid": 100}, "_template": {"revid": 100, "timestamp": "x"},
        "_parser": {"fingerprint": compute_parser_fingerprint()}}))
    (data_dir / "passports").mkdir(parents=True)
    for iso2 in ("DE", "FR"):
        (data_dir / "passports" / f"{iso2}.json").write_text(json.dumps({
            "schema_version": "1.0.0", "passport": iso2, "source_title": f"{iso2} page",
            "source_url": "", "source_revision": "100", "source_timestamp": "2024-01-01T00:00:00Z",
            "generated_at": "2024-01-01T00:00:00Z", "license": "", "attribution": "",
            "records": [dict(_record(c), passport=iso2) for c in CODES]}))
    return data_dir, state_dir, out_dir


def _run_two(env, **kwargs):
    data_dir, state_dir, out_dir = env
    fetched = []

    class Client:
        def revisions(self, titles):
            return {t: {"revid": 100, "timestamp": "2024-01-01T00:00:00Z"} for t in titles}

        def page_wikitext(self, title):
            if not title.startswith("Template:"):
                fetched.append(title)
            return "== T ==", 100

    def parse_page(wikitext, *, passport, title, revid, transclusions):
        return ParseResult(
            records=[dict(_record(c), passport=passport) for c in CODES],
            unmapped_statuses=[{"passport": passport, "destination_name": "X",
                                "raw_status": f"odd {passport}"}],
            unmapped_destinations=[], warnings=[])

    code = run(data_dir=data_dir, state_dir=state_dir, out_dir=out_dir, parse_page=parse_page,
               client=Client(), refresh_pages=False, now=datetime(2026, 12, 1, tzinfo=timezone.utc),
               **kwargs)
    return code, sorted(fetched), json.loads((out_dir / "summary.json").read_text())


def test_missing_file_reparses_every_page_for_a_complete_baseline(tmp_path):
    env = _two_env(tmp_path)
    code, fetched, summary = _run_two(env)
    assert fetched == ["DE page", "FR page"]  # nothing changed, yet both are parsed
    assert summary["new_unmapped"] == EMPTY
    assert _seen(env)["statuses"] == ["odd DE", "odd FR"]
    code, fetched, summary = _run_two(env)  # baseline exists now: nothing to parse
    assert fetched == [] and summary["new_unmapped"] == EMPTY


def test_missing_file_reparse_still_goes_through_the_thresholds(tmp_path):
    """The baseline reparse is not --force: it must not bypass the safety check."""
    env = _two_env(tmp_path)
    p = env[0] / "passports" / "DE.json"
    d = json.loads(p.read_text())
    # 16 published rows vs 10 parsed: a 37% record drop, blocked by the thresholds
    d["records"] = [dict(_record(c), passport="DE") for c in CODES + ["AZ", "BA", "BB", "BD", "BE", "BF"]]
    p.write_text(json.dumps(d))
    code, fetched, summary = _run_two(env)
    assert "DE page" in fetched and [b["passport"] for b in summary["blocked"]] == ["DE"]


def test_missing_file_with_only_does_not_reparse_everything(tmp_path):
    env = _two_env(tmp_path)
    _, fetched, _ = _run_two(env, only=["DE"])
    assert fetched == []
    assert not (env[1] / "unmapped_seen.json").exists()


def test_corrupt_file_self_heals_on_a_full_run(tmp_path):
    env = _two_env(tmp_path)
    (env[1] / "unmapped_seen.json").write_text("{broken")
    code, fetched, summary = _run_two(env)
    assert code == 0 and fetched == ["DE page", "FR page"]  # reparsed like a missing file
    assert (env[1] / "unmapped_seen.json.corrupt").read_text() == "{broken"
    assert _seen(env)["statuses"] == ["odd DE", "odd FR"]  # rebuilt from this run
    assert summary["unmapped_seen_rebuilt"] is True and summary["new_unmapped"] == EMPTY
    top = (env[2] / "report.md").read_text().split("## Discovery")[0]
    assert "state/unmapped_seen.json was unreadable and has been rebuilt" in top
    code, fetched, summary = _run_two(env)  # healed: alerts once only
    assert fetched == [] and summary["unmapped_seen_rebuilt"] is False
    assert "rebuilt" not in (env[2] / "report.md").read_text()


def test_corrupt_backup_overwrites_the_previous_one(tmp_path):
    env = _two_env(tmp_path)
    (env[1] / "unmapped_seen.json.corrupt").write_text("old backup")
    (env[1] / "unmapped_seen.json").write_text("{broken")
    _run_two(env)
    assert (env[1] / "unmapped_seen.json.corrupt").read_text() == "{broken"


def test_corrupt_file_with_only_is_untouched_and_everything_is_new(tmp_path):
    env = _two_env(tmp_path)
    (env[1] / "unmapped_seen.json").write_text("{broken")
    _, fetched, summary = _run_two(env, only=["DE"])
    assert fetched == []
    assert (env[1] / "unmapped_seen.json").read_text() == "{broken"
    assert not (env[1] / "unmapped_seen.json.corrupt").exists()
    assert summary["unmapped_seen_corrupt"] is True and summary["unmapped_seen_rebuilt"] is False


def test_track_corrupt_reports_all_and_does_not_write(tmp_path):
    (tmp_path / "unmapped_seen.json").write_text("{broken")
    results = {"unmapped_statuses": [{"raw_status": "a"}], "unmapped_destinations": [],
               "pages_unmapped": []}
    assert track_unmapped(results, tmp_path, only=True, loaded=(None, True))["statuses"] == ["a"]
    assert (tmp_path / "unmapped_seen.json").read_text() == "{broken"


def test_run_reads_the_seen_file_once(tmp_path, monkeypatch):
    import visa_pipeline.alerts as alerts
    import visa_pipeline.run as run_mod
    calls = []
    real = alerts.load_unmapped_seen
    monkeypatch.setattr(run_mod, "load_unmapped_seen", lambda d: calls.append(d) or real(d))
    monkeypatch.setattr(alerts, "load_unmapped_seen", lambda d: calls.append(d) or real(d))
    _run_two(_two_env(tmp_path))
    assert len(calls) == 1


def test_corrupt_backup_is_gitignored():
    from pathlib import Path
    ignore = (Path(__file__).parent.parent / ".gitignore").read_text().split()
    assert "state/unmapped_seen.json.corrupt" in ignore


HOSTILE = ("x` @someone [l](http://e) #1 http://evil.example *x* a_b|c~d "
           "www.evil.example mail me@evil.example WWW.X.org\nnext\rline")


def test_md_item_neutralises_hostile_text():
    from visa_pipeline.alerts import md_item
    out = md_item(HOSTILE)
    assert out == ("x  &#64;someone &#91;l&#93;(http&#58;//e) &#35;1 http&#58;//evil.example "
                   "&#42;x&#42; a&#95;b&#124;c&#126;d www&#46;evil.example mail me&#64;evil.example "
                   "WWW&#46;X.org next line")
    assert not any(c in out for c in "`@[]*_|~\r\n") and "://" not in out
    assert not re.search(r"(?<!&)#\d", out)  # no live issue reference (entities like &#35; are fine)
    assert "www." not in out.lower() and "@" not in out  # no GFM www/email autolink
    assert md_item("a & <b>") == "a &amp; &lt;b&gt;" and md_item("C#") == "C#"


def test_md_code_only_strips_backticks_and_newlines():
    from visa_pipeline.alerts import md_code
    assert md_code("a`b\nc\rd @x [y] http://e") == "a b c d @x [y] http://e"


def test_report_renders_hostile_items_safely(tmp_path):
    env = _env(tmp_path)
    _run(env, 101)  # baseline
    _run(env, 102, statuses=[HOSTILE], destinations=[HOSTILE])
    top = (env[2] / "report.md").read_text().split("## Discovery")[0]
    for bad in ("@someone", "[l]", "://", "*x*"):
        assert bad not in top
    assert not re.search(r"(?<!&)#\d", top)
    assert "&#64;someone" in top
    assert top.count("`") % 2 == 0 and "`x" not in top  # no code span can be opened by an item
    rest = (env[2] / "report.md").read_text().split("## Discovery")[1]
    assert "- `x  @someone [l](http://e) #1" in rest  # code-span list: stripped, not entity-escaped


def _workflow_step(name):
    import yaml
    from pathlib import Path
    wf = yaml.safe_load((Path(__file__).parent.parent / ".github/workflows/update-data.yml").read_text())
    return next(s for s in wf["jobs"]["update"]["steps"] if s.get("name") == name)


def test_issue_check_fires_on_new_unmapped_accepted_block_and_rebuild():
    script = _workflow_step("Check for pipeline issues")["run"]
    for key in ("new_unmapped", "accepted_after_block", "unmapped_seen_rebuilt"):
        assert key in script


def test_cosmetic_summary_steps_cannot_block_the_deploy():
    for name in ("Summarize run alerts", "Summarize held flips"):
        assert _workflow_step(name).get("continue-on-error") is True


def test_step_summary_uses_the_markdown_helper_and_states_corruption():
    script = _workflow_step("Summarize run alerts")["run"]
    assert "md_item" in script and "unmapped_seen_corrupt" in script
    assert "unmapped_seen_rebuilt" in script


def test_held_flips_are_rendered_through_md_item(tmp_path):
    from visa_pipeline.publish import write_report
    summary = {"pages_found": 0, "pages_mapped": 0, "pages_unmapped": [], "pages_parsed": 0,
               "pages_skipped_unchanged": 0, "rows": 0, "changes": 0, "blocked": [], "failed": [],
               "unmapped_statuses": [], "unmapped_destinations": [],
               "held": [{"passport": "D@E", "destination": "@evil www.x.org", "area": "a [b](http://x) #1",
                         "published_status": "evisa", "held_status": "visa_free", "first_seen": "2026-12-01"}]}
    write_report(tmp_path, summary)
    report = (tmp_path / "report.md").read_text()
    assert "@evil" not in report and "[b]" not in report and "www." not in report and "D@E" not in report
    assert "&#64;evil" in report


def test_held_flips_step_uses_md_item():
    script = _workflow_step("Summarize held flips")["run"]
    assert "md_item" in script

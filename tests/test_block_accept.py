"""A passport blocked by the safety thresholds for BLOCK_ACCEPT_RUNS runs on a stable revision is accepted."""

import json
from datetime import datetime, timedelta, timezone

from visa_pipeline.extract_main import ParseResult
from visa_pipeline.run import BLOCK_ACCEPT_DAYS, BLOCK_ACCEPT_RUNS, run, should_accept_block, update_stale_state

CODES = ["AD", "AE", "AF", "AG", "AL", "AM", "AO", "AR", "AT", "AU",
         "AZ", "BA", "BB", "BD", "BE", "BF", "BG", "BH", "BI", "BJ"]
START = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _record(code, status):
    return {"passport": "DE", "destination": code, "destination_name": code, "area": None,
            "status": status, "alternative_statuses": [], "allowed_stay_days": None,
            "allowed_stay_raw": None, "notes": None, "is_territory_or_restricted": False,
            "source_url": "", "source_revision": "100"}


def _env(tmp_path):
    state_dir, data_dir, out_dir = tmp_path / "state", tmp_path / "data", tmp_path / "out"
    state_dir.mkdir()
    (state_dir / "pages.json").write_text(json.dumps({
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "pages": [{"title": "DE page", "passport": "DE"}]}))
    (data_dir / "passports").mkdir(parents=True)
    (data_dir / "passports" / "DE.json").write_text(json.dumps({
        "schema_version": "1.0.0", "passport": "DE", "source_title": "DE page",
        "source_url": "", "source_revision": "100", "source_timestamp": "2024-01-01T00:00:00Z",
        "generated_at": "2024-01-01T00:00:00Z", "license": "", "attribution": "",
        "records": [_record(c, "visa_required") for c in CODES]}))
    return data_dir, state_dir, out_dir


def _week(env, week, revid, status="evisa", records=None, days=None):
    """One weekly run; the page is at ``revid`` and parses to ``status`` (or ``records``)."""
    data_dir, state_dir, out_dir = env

    class Client:
        def revisions(self, titles):
            return {t: {"revid": revid, "timestamp": "2024-01-01T00:00:00Z"} for t in titles}

        def page_wikitext(self, title):
            return "== T ==", revid

    def parse_page(wikitext, *, passport, title, revid, transclusions):
        recs = records if records is not None else [_record(c, status) for c in CODES]
        return ParseResult(records=recs, unmapped_statuses=[], unmapped_destinations=[], warnings=[])

    code = run(data_dir=data_dir, state_dir=state_dir, out_dir=out_dir, parse_page=parse_page,
               client=Client(), refresh_pages=False, now=START + (timedelta(days=days) if days is not None else timedelta(weeks=week)))
    statuses = {r["status"] for r in
                json.loads((data_dir / "passports" / "DE.json").read_text())["records"]}
    summary = json.loads((out_dir / "summary.json").read_text())
    return code, statuses, summary


def _stale(env):
    return json.loads((env[1] / "stale.json").read_text())


REASON = "20 status changes (max: 15)"
SINCE = "2026-12-01"
NOW = START + timedelta(days=BLOCK_ACCEPT_DAYS)  # 56 days after SINCE


def test_should_accept_block_pure():
    n = BLOCK_ACCEPT_RUNS
    streak = {"reason": "blocked", "blocked_revision": 7, "blocked_runs": n - 1, "blocked_since": SINCE}
    assert should_accept_block(streak, 7, REASON, NOW)          # this run is the Nth, 56 days in
    assert not should_accept_block(streak, 7, REASON, NOW - timedelta(days=1))  # too young
    assert not should_accept_block(dict(streak, blocked_runs=n - 2), 7, REASON, NOW)
    assert not should_accept_block(streak, 8, REASON, NOW)      # revision moved
    assert not should_accept_block(None, 7, REASON, NOW)        # first block
    assert not should_accept_block({"reason": "blocked", "consecutive_runs": 30}, 7, REASON, NOW)
    assert not should_accept_block(dict(streak, reason="failed"), 7, REASON, NOW)
    assert not should_accept_block(dict(streak, blocked_since="junk"), 7, REASON, NOW)
    assert not should_accept_block(streak, 7, "record count dropped 50.0% (20 -> 10)", NOW)
    assert not should_accept_block(streak, 7, "zero records (previous: 20)", NOW)


def test_update_stale_state_streak_fields():
    blocked = {"DE": {"reason": "blocked", "latest_seen_revision": 5}}
    s1 = update_stale_state({}, blocked, {"DE"}, {"DE"}, today="2026-12-01")
    assert (s1["DE"]["blocked_revision"], s1["DE"]["blocked_runs"], s1["DE"]["blocked_since"]) == (5, 1, "2026-12-01")
    s2 = update_stale_state(s1, blocked, {"DE"}, {"DE"}, today="2026-12-08")
    assert (s2["DE"]["blocked_runs"], s2["DE"]["consecutive_runs"], s2["DE"]["blocked_since"]) == (2, 2, "2026-12-01")
    s3 = update_stale_state(s2, {"DE": {"reason": "blocked", "latest_seen_revision": 6}}, {"DE"}, {"DE"},
                            today="2026-12-15")
    assert (s3["DE"]["blocked_revision"], s3["DE"]["blocked_runs"], s3["DE"]["consecutive_runs"]) == (6, 1, 3)
    assert s3["DE"]["blocked_since"] == "2026-12-15"
    s4 = update_stale_state(s3, {"DE": {"reason": "failed", "latest_seen_revision": 6}}, {"DE"}, {"DE"})
    assert "blocked_runs" not in s4["DE"] and "blocked_since" not in s4["DE"] and s4["DE"]["consecutive_runs"] == 4
    s5 = update_stale_state(s3, {}, {"FR"}, {"DE", "FR"})  # --only: DE carried over untouched
    assert s5["DE"] == s3["DE"]


LAST = 8  # weekly run index (56 days after the first blocked run) that accepts


def test_blocked_eight_runs_stays_blocked_until_56_days_pass(tmp_path):
    env = _env(tmp_path)
    for week in range(LAST):  # 8 weekly runs, 49 days
        code, statuses, summary = _week(env, week, 101)
        assert statuses == {"visa_required"} and len(summary["blocked"]) == 1
        assert summary["accepted_after_block"] == []
        assert code == (1 if week + 1 >= 3 else 0)  # existing BLOCKED_ALERT_RUNS behaviour
    code, statuses, summary = _week(env, LAST, 101)
    assert statuses == {"evisa"} and code == 0
    assert summary["blocked"] == []
    acc = summary["accepted_after_block"]
    assert [(a["passport"], a["runs"], a["revision"]) for a in acc] == [("DE", LAST + 1, 101)]
    assert "20 status changes" in acc[0]["reason"]
    assert _stale(env) == {}
    report = (env[2] / "report.md").read_text()
    assert "## Accepted after being blocked" in report
    assert report.index("## Accepted after being blocked") < report.index("## Discovery")
    assert json.loads((env[0] / "status.json").read_text())["passports_stale"] == []
    # accepted data is the new baseline: the next run is quiet
    code, statuses, summary = _week(env, LAST + 1, 101)
    assert code == 0 and summary["accepted_after_block"] == []


def test_many_manual_reruns_in_two_weeks_do_not_accept(tmp_path):
    env = _env(tmp_path)
    for day in range(BLOCK_ACCEPT_RUNS + 4):  # 12 runs in 12 days
        _, statuses, summary = _week(env, 0, 101, days=day)
        assert statuses == {"visa_required"} and summary["accepted_after_block"] == []
    assert _stale(env)["DE"]["blocked_runs"] == BLOCK_ACCEPT_RUNS + 4
    assert _stale(env)["DE"]["blocked_since"] == "2026-12-01"
    _, statuses, summary = _week(env, 0, 101, days=BLOCK_ACCEPT_DAYS)  # 56 days, runs >= 8
    assert statuses == {"evisa"}


def test_revision_change_restarts_the_streak(tmp_path):
    env = _env(tmp_path)
    for week in range(LAST):
        _week(env, week, 101)
    _, statuses, summary = _week(env, LAST, 102)  # page moved on the run that would accept
    assert statuses == {"visa_required"} and summary["accepted_after_block"] == []
    st = _stale(env)["DE"]
    assert (st["blocked_runs"], st["blocked_revision"]) == (1, 102)
    assert st["blocked_since"] == (START + timedelta(weeks=LAST)).date().isoformat()
    assert st["consecutive_runs"] == LAST + 1
    for week in range(LAST + 1, 2 * LAST):
        _, statuses, _ = _week(env, week, 102)
        assert statuses == {"visa_required"}
    _, statuses, summary = _week(env, 2 * LAST, 102)
    assert statuses == {"evisa"} and summary["accepted_after_block"][0]["runs"] == LAST + 1


def test_recovery_clears_the_streak(tmp_path):
    env = _env(tmp_path)
    for week in range(LAST):
        _week(env, week, 101)
    # thresholds pass again (page reverted): streak gone
    _, statuses, _ = _week(env, LAST, 102, status="visa_required")
    assert statuses == {"visa_required"} and _stale(env) == {}
    for week in range(LAST + 1, 2 * LAST + 1):
        _, statuses, _ = _week(env, week, 103)
        assert statuses == {"visa_required"}
    _, statuses, _ = _week(env, 2 * LAST + 1, 103)
    assert statuses == {"evisa"}


def test_zero_records_is_never_accepted(tmp_path):
    env = _env(tmp_path)
    for week in range(LAST + 3):
        code, statuses, summary = _week(env, week, 101, records=[])
        assert code == 1 and statuses == {"visa_required"}
        assert summary["accepted_after_block"] == [] and len(summary["failed"]) == 1


def test_record_drop_block_is_never_accepted(tmp_path):
    env = _env(tmp_path)
    few = [_record(c, "visa_required") for c in CODES[:10]]  # 50% drop
    for week in range(LAST + 4):
        _, _, summary = _week(env, week, 101, records=few)
        assert "record count dropped" in summary["blocked"][0]["reason"]
        assert summary["accepted_after_block"] == []
    assert len(json.loads((env[0] / "passports" / "DE.json").read_text())["records"]) == 20

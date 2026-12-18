"""A passport blocked by the safety thresholds for BLOCK_ACCEPT_RUNS runs on a stable revision is accepted."""

import json
from datetime import datetime, timedelta, timezone

from visa_pipeline.extract_main import ParseResult
from visa_pipeline.run import BLOCK_ACCEPT_RUNS, run, should_accept_block, update_stale_state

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


def _week(env, week, revid, status="evisa", records=None):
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
               client=Client(), refresh_pages=False, now=START + timedelta(weeks=week))
    statuses = {r["status"] for r in
                json.loads((data_dir / "passports" / "DE.json").read_text())["records"]}
    summary = json.loads((out_dir / "summary.json").read_text())
    return code, statuses, summary


def _stale(env):
    return json.loads((env[1] / "stale.json").read_text())


def test_should_accept_block_pure():
    n = BLOCK_ACCEPT_RUNS
    streak = {"reason": "blocked", "blocked_revision": 7, "blocked_runs": n - 1}
    assert should_accept_block(streak, 7)                       # this run is the Nth
    assert not should_accept_block(dict(streak, blocked_runs=n - 2), 7)
    assert not should_accept_block(streak, 8)                   # revision moved
    assert not should_accept_block(None, 7)                     # first block
    assert not should_accept_block({"reason": "blocked", "consecutive_runs": 30}, 7)  # no streak field (old state)
    assert not should_accept_block(dict(streak, reason="failed"), 7)


def test_update_stale_state_streak_fields():
    blocked = {"DE": {"reason": "blocked", "latest_seen_revision": 5}}
    s1 = update_stale_state({}, blocked, {"DE"}, {"DE"})
    assert (s1["DE"]["blocked_revision"], s1["DE"]["blocked_runs"]) == (5, 1)
    s2 = update_stale_state(s1, blocked, {"DE"}, {"DE"})
    assert (s2["DE"]["blocked_runs"], s2["DE"]["consecutive_runs"]) == (2, 2)
    s3 = update_stale_state(s2, {"DE": {"reason": "blocked", "latest_seen_revision": 6}}, {"DE"}, {"DE"})
    assert (s3["DE"]["blocked_revision"], s3["DE"]["blocked_runs"], s3["DE"]["consecutive_runs"]) == (6, 1, 3)
    s4 = update_stale_state(s3, {"DE": {"reason": "failed", "latest_seen_revision": 6}}, {"DE"}, {"DE"})
    assert "blocked_runs" not in s4["DE"] and s4["DE"]["consecutive_runs"] == 4
    s5 = update_stale_state(s3, {}, {"FR"}, {"DE", "FR"})  # --only: DE carried over untouched
    assert s5["DE"] == s3["DE"]


def test_blocked_seven_times_stays_blocked_eighth_accepts(tmp_path):
    env = _env(tmp_path)
    for week in range(BLOCK_ACCEPT_RUNS - 1):
        code, statuses, summary = _week(env, week, 101)
        assert statuses == {"visa_required"} and len(summary["blocked"]) == 1
        assert summary["accepted_after_block"] == []
        assert code == (1 if week + 1 >= 3 else 0)  # existing BLOCKED_ALERT_RUNS behaviour
    code, statuses, summary = _week(env, BLOCK_ACCEPT_RUNS - 1, 101)
    assert statuses == {"evisa"} and code == 0
    assert summary["blocked"] == []
    assert summary["accepted_after_block"] == [
        {"passport": "DE", "runs": BLOCK_ACCEPT_RUNS, "revision": 101,
         "reason": summary["accepted_after_block"][0]["reason"]}]
    assert "20 status changes" in summary["accepted_after_block"][0]["reason"]
    assert _stale(env) == {}
    report = (env[2] / "report.md").read_text()
    assert "## Accepted after being blocked" in report
    assert report.index("## Accepted after being blocked") < report.index("## Discovery")
    assert json.loads((env[0] / "status.json").read_text())["passports_stale"] == []
    # accepted data is the new baseline: the next run is quiet
    code, statuses, summary = _week(env, BLOCK_ACCEPT_RUNS, 101)
    assert code == 0 and summary["accepted_after_block"] == []


def test_revision_change_restarts_the_streak(tmp_path):
    env = _env(tmp_path)
    for week in range(BLOCK_ACCEPT_RUNS - 1):
        _week(env, week, 101)
    _, statuses, summary = _week(env, 7, 102)  # page moved on the 8th run
    assert statuses == {"visa_required"} and summary["accepted_after_block"] == []
    assert _stale(env)["DE"]["blocked_runs"] == 1 and _stale(env)["DE"]["blocked_revision"] == 102
    assert _stale(env)["DE"]["consecutive_runs"] == BLOCK_ACCEPT_RUNS
    for week in range(8, 8 + BLOCK_ACCEPT_RUNS - 2):
        _, statuses, _ = _week(env, week, 102)
        assert statuses == {"visa_required"}
    _, statuses, summary = _week(env, 8 + BLOCK_ACCEPT_RUNS - 2, 102)
    assert statuses == {"evisa"} and summary["accepted_after_block"][0]["runs"] == BLOCK_ACCEPT_RUNS


def test_recovery_clears_the_streak(tmp_path):
    env = _env(tmp_path)
    for week in range(BLOCK_ACCEPT_RUNS - 1):
        _week(env, week, 101)
    # thresholds pass again (page reverted): streak gone
    _, statuses, _ = _week(env, 7, 102, status="visa_required")
    assert statuses == {"visa_required"} and _stale(env) == {}
    for week in range(8, 8 + BLOCK_ACCEPT_RUNS - 1):
        _, statuses, _ = _week(env, week, 103)
        assert statuses == {"visa_required"}
    _, statuses, _ = _week(env, 8 + BLOCK_ACCEPT_RUNS - 1, 103)
    assert statuses == {"evisa"}


def test_zero_records_is_never_accepted(tmp_path):
    env = _env(tmp_path)
    for week in range(BLOCK_ACCEPT_RUNS + 3):
        code, statuses, summary = _week(env, week, 101, records=[])
        assert code == 1 and statuses == {"visa_required"}
        assert summary["accepted_after_block"] == [] and len(summary["failed"]) == 1


def test_record_drop_block_is_accepted_too(tmp_path):
    env = _env(tmp_path)
    few = [_record(c, "visa_required") for c in CODES[:10]]  # 50% drop
    for week in range(BLOCK_ACCEPT_RUNS - 1):
        _, _, summary = _week(env, week, 101, records=few)
        assert "record count dropped" in summary["blocked"][0]["reason"]
    _, _, summary = _week(env, BLOCK_ACCEPT_RUNS - 1, 101, records=few)
    assert len(summary["accepted_after_block"]) == 1
    assert len(json.loads((env[0] / "passports" / "DE.json").read_text())["records"]) == 10

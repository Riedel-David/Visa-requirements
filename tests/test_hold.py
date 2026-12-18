from datetime import datetime, timezone

from visa_pipeline.hold import apply_hold, HOLD_DAYS

NOW = datetime(2026, 12, 20, 6, 0, tzinfo=timezone.utc)


def rec(dest, status, area=None):
    return {"destination": dest, "area": area, "status": status}


def entry(first_seen, held="visa_free", pub="visa_required"):
    return {"SA|": {"held_status": held, "published_status": pub, "first_seen": first_seen}}


def test_flip_is_held_and_old_record_kept():
    out, ents, held = apply_hold([rec("SA", "visa_free"), rec("FR", "visa_free")],
                                 [rec("SA", "visa_required"), rec("FR", "visa_free")], {}, NOW)
    assert [r["status"] for r in out] == ["visa_required", "visa_free"]
    assert ents == {"SA|": {"held_status": "visa_free", "published_status": "visa_required",
                            "first_seen": "2026-12-20"}}
    assert held[0]["destination"] == "SA" and held[0]["first_seen"] == "2026-12-20"


def test_same_flip_under_seven_days_stays_held_and_keeps_first_seen():
    out, ents, held = apply_hold([rec("SA", "visa_free")], [rec("SA", "visa_required")],
                                 entry("2026-12-14"), NOW)
    assert out[0]["status"] == "visa_required"
    assert ents["SA|"]["first_seen"] == "2026-12-14"


def test_same_flip_after_seven_days_is_released():
    assert HOLD_DAYS == 7
    out, ents, held = apply_hold([rec("SA", "visa_free")], [rec("SA", "visa_required")],
                                 entry("2026-12-13"), NOW)
    assert out[0]["status"] == "visa_free" and ents == {} and held == []


def test_changed_published_value_restarts_clock():
    out, ents, _ = apply_hold([rec("SA", "visa_free")], [rec("SA", "evisa")],
                              entry("2026-12-01"), NOW)
    assert out[0]["status"] == "evisa"
    assert ents["SA|"]["first_seen"] == "2026-12-20"
    assert ents["SA|"]["published_status"] == "evisa"


def test_unreadable_first_seen_restarts_clock():
    out, ents, _ = apply_hold([rec("SA", "visa_free")], [rec("SA", "visa_required")],
                              entry("garbage"), NOW)
    assert out[0]["status"] == "visa_required" and ents["SA|"]["first_seen"] == "2026-12-20"


def test_revert_drops_entry():
    out, ents, held = apply_hold([rec("SA", "visa_required")], [rec("SA", "visa_required")],
                                 entry("2026-12-01"), NOW)
    assert out[0]["status"] == "visa_required" and ents == {} and held == []


def test_removed_row_drops_entry():
    out, ents, held = apply_hold([rec("FR", "visa_free")], [rec("SA", "visa_required")],
                                 entry("2026-12-01"), NOW)
    assert ents == {} and held == []


def test_other_flips_not_held():
    for old, new in [("visa_free", "visa_required"), ("visa_required", "evisa"),
                     ("visa_required", "special"), ("special", "visa_free"),
                     ("visa_free", "visa_free")]:
        out, ents, _ = apply_hold([rec("SA", new)], [rec("SA", old)], {}, NOW)
        assert out[0]["status"] == new and ents == {}, (old, new)


def test_every_restrictive_status_is_held():
    for old in ["visa_on_arrival", "eta", "evisa", "visa_required", "permit_required",
                "admission_refused", "travel_ban"]:
        out, ents, _ = apply_hold([rec("SA", "visa_free")], [rec("SA", old)], {}, NOW)
        assert out[0]["status"] == old and "SA|" in ents, old


def test_area_rows_are_keyed_separately():
    prev = [rec("CN", "visa_required", "Hong Kong"), rec("CN", "visa_required", "Macau")]
    new = [rec("CN", "visa_free", "Hong Kong"), rec("CN", "visa_required", "Macau")]
    out, ents, _ = apply_hold(new, prev, {}, NOW)
    assert list(ents) == ["CN|Hong Kong"] and out[0]["status"] == "visa_required"


def test_no_previous_file_publishes_everything():
    new = [rec("SA", "visa_free")]
    out, ents, held = apply_hold(new, None, {}, NOW)
    assert out == new and ents == {} and held == []


def test_corrupt_state_fails_closed(tmp_path):
    from visa_pipeline.run import load_held_state
    (tmp_path / "held.json").write_text("{not json")
    state, corrupt = load_held_state(tmp_path)
    assert state == {} and corrupt is True
    # a flip is held (and, with no readable entries, never released)
    out, ents, _ = apply_hold([rec("SA", "visa_free")], [rec("SA", "visa_required")], state, NOW)
    assert out[0]["status"] == "visa_required" and "SA|" in ents


def test_missing_state_is_empty_not_corrupt(tmp_path):
    from visa_pipeline.run import load_held_state
    assert load_held_state(tmp_path) == ({}, False)


def test_run_holds_flip_publishes_rest_and_reparses_until_release(tmp_path):
    import json
    from visa_pipeline.extract_main import ParseResult
    from visa_pipeline.run import run
    from test_run import _two_page_env, _TwoPageClient, _record, CODES

    env = _two_page_env(tmp_path, {"DE": {"revid": 100}, "FR": {"revid": 100}})
    data_dir, state_dir, out_dir = env

    class Client(_TwoPageClient):
        def revisions(self, titles):
            return {t: {"revid": 200, "timestamp": "2024-01-01T00:00:00Z"} for t in titles}

        def page_wikitext(self, title):
            text, _ = super().page_wikitext(title)
            return text, 200

    def parse_page(wikitext, *, passport, title, revid, transclusions):
        status = {"AD": "visa_free", "AE": "evisa"}
        return ParseResult(records=[dict(_record(c, status.get(c, "visa_required")),
                                         passport=passport) for c in CODES],
                           unmapped_statuses=[], unmapped_destinations=[], warnings=[])

    def go(now):
        client = Client()
        code = run(data_dir=data_dir, state_dir=state_dir, out_dir=out_dir,
                   parse_page=parse_page, client=client, refresh_pages=False, now=now)
        de = json.loads((data_dir / "passports" / "DE.json").read_text())
        return code, client, {r["destination"]: r["status"] for r in de["records"]}

    code, client, st = go(datetime(2024, 6, 1, tzinfo=timezone.utc))
    assert code == 0 and st["AD"] == "visa_required" and st["AE"] == "evisa"
    assert json.loads((state_dir / "revisions.json").read_text())["DE"]["revid"] == 200
    held = json.loads((state_dir / "held.json").read_text())
    assert held["DE"]["AD|"]["first_seen"] == "2024-06-01"
    summary = json.loads((out_dir / "summary.json").read_text())
    assert sorted((h["passport"], h["destination"]) for h in summary["held"]) == [("DE", "AD"), ("FR", "AD")]
    assert "AD" in (out_dir / "report.md").read_text()
    changelog = (out_dir / "changelog.md").read_text()
    assert "AE" in changelog and "AD" not in changelog

    # revision unchanged, but a held passport is reparsed; still held under 7 days
    code, client, st = go(datetime(2024, 6, 5, tzinfo=timezone.utc))
    assert "DE page" in client.fetched and st["AD"] == "visa_required"

    # after HOLD_DAYS it is released and the entry removed
    code, client, st = go(datetime(2024, 6, 8, tzinfo=timezone.utc))
    assert st["AD"] == "visa_free"
    assert json.loads((state_dir / "held.json").read_text()) == {}
    code, client, st = go(datetime(2024, 6, 9, tzinfo=timezone.utc))
    assert "DE page" not in client.fetched


from datetime import datetime, timezone  # noqa: E402

# Internal contracts (binding for all modules)

Package: `src/visa_pipeline/`. Python 3.11+. Tests: `tests/`, fixtures in `tests/fixtures/`.

## Module ownership

| Module | Owner branch | Purpose |
|---|---|---|
| `clean.py`, `table.py`, `status.py`, `stay.py`, `countries.py`, `transclusions.py`, `extract_main.py`, `overrides/destinations.json` | parser | wikitext -> records |
| `api.py`, `discover.py`, `demonyms.py`, `validate.py`, `publish.py`, `run.py`, `__main__.py`, `schema/passport.schema.json`, `overrides/passports.json`, `exports.py`, `iso3.json`, `schema/index.schema.json`, `schema/status.schema.json` | pipeline | fetch, state, safety, output |
| `.github/`, `README.md`, `DATA_FORMAT.md`, `LICENSE`, `LICENSE-DATA.md`, community files | repo-setup | hygiene, workflow, docs |

`overrides/` lives at `src/visa_pipeline/overrides/` (package data).

## Parser API (parser branch provides, pipeline branch calls)

```python
# visa_pipeline/transclusions.py
def parse_template(wikitext: str) -> dict[str, str]:
    """Split 'Template:Transcluded sections for the visa articles' wikitext into
    {section heading: section wikitext}. Used to resolve
    {{#section-h::Template:Transcluded sections for the visa articles|<heading>}}."""

# visa_pipeline/extract_main.py
@dataclass
class ParseResult:
    records: list[dict]               # Record dicts, see below
    unmapped_statuses: list[dict]     # {"passport","destination_name","raw_status"}
    unmapped_destinations: list[dict] # {"passport","destination_name","section"}
    warnings: list[str]

def parse_page(wikitext: str, *, passport: str, title: str, revid: int,
               transclusions: dict[str, str]) -> ParseResult: ...
```

`parse_page` must be pure (no network). Pipeline imports `TEMPLATE_TITLE` from
`transclusions.py` = `"Template:Transcluded sections for the visa articles"`.

## Status enum

`visa_free | visa_on_arrival | eta | evisa | visa_required | permit_required | admission_refused | special | travel_ban`

Order = least to most restrictive (`special` and `travel_ban` sit outside the order). For combined statuses
("eVisa / Visa on arrival"), `status` is the least restrictive one and the others go in
`alternative_statuses`, in the order they appear. Exception: a `travel_ban` part always wins
(the traveller's government forbids travel whatever the destination allows); the destination's
own status stays in `alternative_statuses`. Unmapped text becomes `special` and is
added to `unmapped_statuses`. Never guess.

## Record (one per passport x destination x area)

```json
{
  "passport": "DE",
  "destination": "JP",
  "destination_name": "Japan",
  "area": null,
  "status": "visa_free",
  "alternative_statuses": [],
  "allowed_stay_days": 90,
  "allowed_stay_raw": "90 days",
  "notes": "cleaned plain text, bullets joined with '\n'",
  "is_territory_or_restricted": false,
  "source_url": "https://en.wikipedia.org/wiki/Visa_requirements_for_German_citizens",
  "source_revision": "1379323599"
}
```

- `destination`: ISO 3166-1 alpha-2, or a user-assigned X-code from `overrides/destinations.json`
  (XK Kosovo, XN Northern Cyprus, XS Somaliland, others assigned there). If a name can't be
  mapped, the row is skipped and listed in `unmapped_destinations`.
- `area`: null for whole-country rows. Set for sub-national rows (e.g. "Tibet Autonomous Region",
  "Brest and Grodno"). For those rows, `destination` is the sovereign's code.
- `allowed_stay_days`: int or null. `allowed_stay_raw`: cleaned cell text or null. On a few `special` rows it holds the
  status cell's text instead, when that text is a stay value (see `known-gaps.md`).
- Unique key within a passport: `(destination, area)`. Duplicates: keep the first, add a warning.

## Per-passport file `data/passports/<ISO2>.json`

```json
{
  "schema_version": "1.1.0",
  "passport": "DE",
  "source_title": "Visa requirements for German citizens",
  "source_url": "...",
  "source_revision": "1379323599",
  "source_timestamp": "2026-10-09T12:34:56Z",
  "generated_at": "2026-10-30T06:00:00Z",
  "license": "CC BY-SA 4.0",
  "attribution": "Derived from Wikipedia ... (see LICENSE-DATA.md)",
  "records": [ ... sorted by destination, then area (null first) ... ]
}
```

`data/index.json`: `schema_version`, `generated_at`, `disclaimer`, `license`, `license_url`,
`attribution`, `passports: {ISO2: {file, source_title, source_url, source_revision,
source_timestamp, record_count, last_changed}}`. `data/all.json` is minified:
`{schema_version, generated_at, disclaimer, license, attribution, passports: {ISO2: [records]}}`.

Disclaimer text (verbatim in README and index.json):
"Visa data is community-sourced from Wikipedia and may be incomplete, outdated or wrong. Always
verify entry requirements with the official embassy or government source of the destination
before travelling."

## CLI (pipeline branch provides, workflow calls)

`python -m visa_pipeline run [--data data] [--state state] [--out out] [--only DE,US]
[--max-status-changes 15] [--max-record-drop-pct 10] [--force] [--refresh-pages] [--min-interval 1.0]`
(`--force` bypasses the diff thresholds, not the 24h cooling-off, not the hold on flips to `visa_free`, and not zero-row detection.)

- `data/` = published, committed output. Also the "previous run" for diffs.
- `state/` = committed run state: `pages.json` (discovered pages + mapping), `revisions.json`, `stale.json` (per-passport stale streaks) and `held.json` (`{iso2: {"DEST|AREA": {held_status, published_status, first_seen}}}`: a row that flips to `visa_free` from any more restrictive status keeps its old published value until the same value is seen again 7+ days after `first_seen`; passports with entries are reparsed every run; an unreadable file is left untouched, every parsed flip is held and the run exits 1). A mass flip is held silently (the change cap does not see it) and the cap applies when the rows are released a week later; this is known behaviour.
  `unmapped_seen.json` (`{statuses, destinations, pages}`, sorted lists) holds every unmapped status text, destination name and page title seen so far (`alerts.py`). Items outside it are reported as `new_unmapped` (summary, top of `report.md`, step summary) and open the `data-pipeline` issue; the set only grows, so a recurring item alerts once. A missing file is a baseline (stored, no alert; `--only` runs never baseline); an unreadable file on a full run self-heals: it is copied to `state/unmapped_seen.json.corrupt` (gitignored, overwritten each time), rebuilt like a missing file (reparse, baseline, no per-item alert), and the run alerts once with `unmapped_seen_rebuilt` (report and step summary; the issue opens; exit code stays 0); on a `--only` run it is left untouched and everything counts as new (`unmapped_seen_corrupt`). The file is read once per run. Known limitations: the baseline can miss unmapped items from passports deferred by cooling-off on the baseline run, and `held.json` corruption exits 1 and needs a human by design. `unmapped_seen.json` is committed before the issue step, so if issue creation fails the items count as seen; the failed step turns the run red and notifies, so the maintainer still hears about it. Wikipedia-sourced items are rendered through `alerts.md_item` (no backticks/newlines; `@ [ ] < > & * _ | ~`, `#<digit>` and `://` are entity-escaped), or `alerts.md_code` inside code spans (backticks and newlines only). The two step-summary steps are `continue-on-error`, so a cosmetic summary can never block the Pages deploy.
- `data/status.json` = rewritten on every full run (`--only` runs leave it alone).
- `out/` = gitignored run artifacts: `summary.json`, `report.md`, `changelog.md`.
- Exit 0 = ok (blocked passports allowed, unless the streak rule below applies). Exit 1 = a hard failure (zero rows where rows existed
  before, an exception on a page, schema-invalid output), or a passport that is blocked by the thresholds
  and stale for 3+ consecutive runs (any reason) (`BLOCKED_ALERT_RUNS` in `run.py`; written before exiting so the
  failed-run notification fires). Good passports are still written before exiting 1.
  A blocked passport is accepted (published as if the thresholds had passed, stale entry cleared, WARNING logged, listed in `accepted_after_block` with `passport`, `runs`, `changed_rows`, `reason`) on the `BLOCK_ACCEPT_RUNS` (8th) consecutive run blocked by the same diff, provided the streak spans `BLOCK_ACCEPT_DAYS` (49) days: the 8th weekly run, and manual re-runs cannot shorten the wait. The streak follows the blocked diff, not the page revision: `blocked_signature` is a 16-hex hash of the sorted (destination, area, old, new) status rows that differ, so unrelated edits do not restart it, while a different diff, a different block reason (`blocked_reason_kind`: `status_changes` or `other`) or a clean run or a failed run resets it; a cooling-off deferral is neutral (the counters are carried over unchanged). A blocked run also drops the passport's `held.json` entries, so hold timers restart on the first run its data is published again. `state/stale.json` entries carry `blocked_signature`, `blocked_reason_kind`, `blocked_runs` and `blocked_since` (UTC date); entries from older versions restart counting. Only a "N status changes" block qualifies: a record-count drop or zero rows is never accepted. Only the diff thresholds are bypassed: not the hold (applied first, so held rows are not part of the diff; on acceptance the hold is applied again with empty timers, so a flip to `visa_free` waits `HOLD_DAYS` from the accepting run), the cooling-off, or zero-row detection.
- `out/summary.json`: `{"pages_found", "pages_mapped", "pages_unmapped": [...], "pages_parsed",
  "pages_skipped_unchanged", "rows", "blocked": [{"passport","reason"}], "failed":
  [{"passport","reason"}], "unmapped_statuses": [...], "unmapped_destinations": [...],
  "deferred": [{"passport","revid","timestamp"}], "accepted_after_block": [{"passport","runs","revision","reason"}], "unmapped_seen_corrupt": bool, "unmapped_seen_rebuilt": bool, "new_unmapped": {"statuses": [], "destinations": [], "pages": []}, "changes": n}`.

## Wikipedia access

Contact for the User-Agent comes from env `VISA_PIPELINE_CONTACT`, default
`https://github.com/Riedel-David/Visa-requirements`.
UA: `VisaApp-DataPipeline/<version> (<contact>)`. Only `https://en.wikipedia.org/w/api.php`.

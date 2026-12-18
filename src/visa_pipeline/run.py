"""Main pipeline orchestration."""

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from importlib import metadata
from pathlib import Path
from typing import Any, Callable

from .api import WikiClient
from .discover import get_pages
from .extract_main import parse_page as default_parse_page
from .transclusions import TEMPLATE_TITLE, parse_template
from .validate import (
    load_schema,
    validate_passport_file,
    validate_status_file,
    load_previous_passport,
    check_safety,
    block_signature,
    status_change_rows,
    get_changes_for_changelog
)
from .publish import (
    format_passport_data,
    write_passport_file,
    write_index_json,
    build_status,
    write_status_json,
    write_all_json,
    write_changelog,
    write_report,
    write_summary_json
)
from .exports import write_csv_exports
from .hold import apply_hold
from .alerts import backup_corrupt, load_unmapped_seen, track_unmapped


logger = logging.getLogger(__name__)

# A changed page younger than this is deferred (vandalism usually gets reverted quickly)
COOLING_OFF_HOURS = 24

# A passport blocked by the safety thresholds this many runs in a row makes the run exit
# non-zero (after everything is written), so the failed-run notification fires
BLOCKED_ALERT_RUNS = 3

# A passport blocked by the same "N status changes" diff on this many consecutive runs, over
# at least BLOCK_ACCEPT_DAYS days, is accepted on that run: the 8th weekly run (7 weeks =
# 49 days after the first). The streak follows the blocked diff, not the page revision, so
# unrelated edits do not restart it. Only the diff thresholds are bypassed, never the hold,
# the cooling-off or zero-row detection.
BLOCK_ACCEPT_RUNS = 8
# Manual re-runs cannot shorten the wait: 8 runs must also span this many days
BLOCK_ACCEPT_DAYS = 49


def compute_parser_fingerprint() -> str:
    """Compute a SHA256 fingerprint of all parser modules and overrides.

    Returns:
        Hex string of the SHA256 hash
    """
    hasher = hashlib.sha256()

    # Parser modules (in order)
    parser_modules = [
        'clean.py',
        'table.py',
        'status.py',
        'stay.py',
        'countries.py',
        'transclusions.py',
        'extract_main.py'
    ]

    package_dir = Path(__file__).parent

    for module_name in parser_modules:
        module_path = package_dir / module_name
        if module_path.exists():
            hasher.update(module_path.read_bytes())

    # Override files (sorted by name)
    overrides_dir = package_dir / "overrides"
    if overrides_dir.exists():
        for override_file in sorted(overrides_dir.iterdir()):
            if override_file.is_file():
                hasher.update(override_file.read_bytes())

    # Installed parser-library version: an upgrade can change parse results
    try:
        parser_lib_version = metadata.version("mwparserfromhell")
    except metadata.PackageNotFoundError:
        parser_lib_version = "unknown"
    hasher.update(f"mwparserfromhell=={parser_lib_version}".encode())
    try:
        country_lib_version = metadata.version("pycountry")
    except metadata.PackageNotFoundError:
        country_lib_version = "unknown"
    hasher.update(f"pycountry=={country_lib_version}".encode())

    return hasher.hexdigest()


def load_all_existing_passports(data_dir: Path) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """
    Load all existing passport files.

    Returns:
        Tuple of (passport_metadata, all_passports_data)
    """
    passport_metadata = {}
    all_passports_data = {}

    passports_dir = data_dir / "passports"
    if not passports_dir.exists():
        return passport_metadata, all_passports_data

    for passport_file in passports_dir.glob("*.json"):
        iso2 = passport_file.stem
        # A malformed published file must fail loudly: skipping it would drop
        # the passport from index.json and all.json.
        with open(passport_file) as f:
            data = json.load(f)

        passport_metadata[iso2] = {
            "title": data["source_title"],
            "revid": int(data["source_revision"]),
            "timestamp": data["source_timestamp"],
            "record_count": len(data["records"]),
            "last_changed": data.get("generated_at", data["source_timestamp"])
        }
        all_passports_data[iso2] = data["records"]

    return passport_metadata, all_passports_data


def load_revisions_state(state_dir: Path) -> dict[str, dict[str, Any]]:
    """Load revisions state file."""
    revisions_file = state_dir / "revisions.json"
    if not revisions_file.exists():
        return {}

    with open(revisions_file) as f:
        return json.load(f)


def save_revisions_state(state_dir: Path, revisions: dict[str, dict[str, Any]]) -> None:
    """Save revisions state file."""
    state_dir.mkdir(parents=True, exist_ok=True)
    revisions_file = state_dir / "revisions.json"

    with open(revisions_file, "w") as f:
        json.dump(revisions, f, indent=2, ensure_ascii=False)
        f.write("\n")


def load_stale_state(state_dir: Path) -> dict[str, dict[str, Any]]:
    """Load per-passport stale tracking: iso2 -> {reason, consecutive_runs, latest_seen_revision}."""
    stale_file = state_dir / "stale.json"
    if not stale_file.exists():
        return {}

    with open(stale_file) as f:
        return json.load(f)


def save_stale_state(state_dir: Path, stale: dict[str, dict[str, Any]]) -> None:
    """Save stale tracking state file."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / "stale.json", "w") as f:
        json.dump(dict(sorted(stale.items())), f, indent=2, ensure_ascii=False)
        f.write("\n")


def load_held_state(state_dir: Path) -> tuple[dict[str, dict[str, dict[str, str]]], bool]:
    """Load held flips: iso2 -> {"DEST|AREA": {held_status, published_status, first_seen}}.

    Returns (state, corrupt). An unreadable file yields ({}, True): the caller
    then holds every flip and releases nothing (fail closed).
    """
    held_file = state_dir / "held.json"
    if not held_file.exists():
        return {}, False
    try:
        with open(held_file) as f:
            data = json.load(f)
        if not (isinstance(data, dict) and all(
                isinstance(entries, dict) and all(
                    isinstance(e, dict) and all(isinstance(v, str) for v in e.values())
                    for e in entries.values())
                for entries in data.values())):
            raise ValueError("unexpected structure")
        return data, False
    except (OSError, ValueError) as e:
        logger.error(f"state/held.json unreadable ({e}); holding all flips to visa_free")
        return {}, True


def save_held_state(state_dir: Path, held: dict[str, dict[str, dict[str, str]]]) -> None:
    """Save held flips state file (deterministic, sorted)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    out = {iso2: dict(sorted(entries.items())) for iso2, entries in sorted(held.items()) if entries}
    with open(state_dir / "held.json", "w") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
        f.write("\n")


def update_stale_state(
    previous: dict[str, dict[str, Any]],
    stale_now: dict[str, dict[str, Any]],
    processed: set[str],
    known: set[str],
    today: str | None = None
) -> dict[str, dict[str, Any]]:
    """Compute the new stale state.

    Passports processed this run (``processed``) are recounted: stale ones continue
    their streak whatever the reason (a blocked page that is deferred one week by a fresh edit is still stuck), clean ones are
    dropped. Entries for passports not processed (``--only``) carry over unchanged
    if still ``known``.
    """
    today_str = today or datetime.now(timezone.utc).date().isoformat()
    new_state = {iso2: entry for iso2, entry in previous.items()
                 if iso2 not in processed and iso2 in known}
    for iso2, entry in stale_now.items():
        prev = previous.get(iso2)
        runs = prev["consecutive_runs"] + 1 if prev else 1
        new_state[iso2] = {
            "reason": entry["reason"],
            "consecutive_runs": runs,
            "latest_seen_revision": entry["latest_seen_revision"],
        }
        if entry["reason"] == "blocked":
            # Acceptance streak: consecutive blocked runs with the same blocked diff
            sig, kind = entry.get("blocked_signature"), entry.get("blocked_reason_kind")
            same = bool(prev and prev.get("reason") in ("blocked", "cooling_off") and sig is not None
                        and prev.get("blocked_signature") == sig
                        and prev.get("blocked_reason_kind") == kind)
            new_state[iso2]["blocked_signature"] = sig
            new_state[iso2]["blocked_reason_kind"] = kind
            new_state[iso2]["blocked_runs"] = prev["blocked_runs"] + 1 if same else 1
            new_state[iso2]["blocked_since"] = (
                prev.get("blocked_since") or today_str if same else today_str)
        elif entry["reason"] == "cooling_off" and prev and prev.get("blocked_signature") is not None:
            # A deferral is neutral for the acceptance streak: no increment, no reset
            for key in ("blocked_signature", "blocked_reason_kind", "blocked_runs", "blocked_since"):
                new_state[iso2][key] = prev[key]
    return new_state


def should_accept_block(prev_entry: dict[str, Any] | None, signature: str,
                        kind: str, now: datetime) -> bool:
    """True if a passport blocked again this run (blocked diff ``signature``, reason
    ``kind``) has now been blocked by that same diff ``BLOCK_ACCEPT_RUNS`` runs in a row
    over at least ``BLOCK_ACCEPT_DAYS`` days. ``prev_entry`` is its stale.json entry from
    the previous run. Only a "status_changes" block is ever accepted: a record drop or
    zero rows may be a real breakage.
    """
    if not (prev_entry and prev_entry.get("reason") in ("blocked", "cooling_off")
            and kind == "status_changes"
            and prev_entry.get("blocked_reason_kind") == kind
            and prev_entry.get("blocked_signature") == signature
            and prev_entry.get("blocked_runs", 0) + 1 >= BLOCK_ACCEPT_RUNS):
        return False
    try:
        since = datetime.fromisoformat(str(prev_entry.get("blocked_since"))).replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return now - since >= timedelta(days=BLOCK_ACCEPT_DAYS)


def needs_update(
    iso2: str,
    revid: int,
    stored_revisions: dict[str, dict[str, Any]],
    data_dir: Path,
    force: bool
) -> bool:
    """Check if a passport needs updating."""
    if force:
        return True

    # Check if output file is missing
    output_file = data_dir / "passports" / f"{iso2}.json"
    if not output_file.exists():
        return True

    # Check if revid changed
    if iso2 not in stored_revisions:
        return True

    return stored_revisions[iso2]["revid"] != revid


def is_cooling_off(
    iso2: str,
    revid: int,
    timestamp: str,
    stored_revisions: dict[str, dict[str, Any]],
    data_dir: Path,
    now: datetime
) -> bool:
    """True if a changed page's latest revision is too young to publish.

    Only pages that already have published data are deferred (also when their
    stored revision was dropped after a failure); a never-parsed page is parsed
    regardless.
    """
    if stored_revisions.get(iso2, {}).get("revid") == revid:
        return False
    if not (data_dir / "passports" / f"{iso2}.json").exists():
        return False
    try:
        revised_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        # Unreadable timestamp: don't defer, parse as before
        return False
    if revised_at.tzinfo is None:
        revised_at = revised_at.replace(tzinfo=timezone.utc)
    return now - revised_at < timedelta(hours=COOLING_OFF_HOURS)


def run(
    data_dir: Path = Path("data"),
    state_dir: Path = Path("state"),
    out_dir: Path = Path("out"),
    only: list[str] | None = None,
    max_status_changes: int = 15,
    max_record_drop_pct: int = 10,
    force: bool = False,
    refresh_pages: bool = False,
    min_interval: float = 1.0,
    parse_page: Callable | None = None,
    client: WikiClient | None = None,
    now: datetime | None = None
) -> int:
    """
    Run the visa requirements pipeline.

    Args:
        data_dir: Data directory (published output)
        state_dir: State directory (pages, revisions)
        out_dir: Output directory (report, changelog, summary)
        only: Optional list of ISO2 codes to process
        max_status_changes: Maximum allowed status changes
        max_record_drop_pct: Maximum allowed record drop percentage
        force: Force reparse all pages
        refresh_pages: Force refresh page discovery
        min_interval: Minimum seconds between API requests
        parse_page: Parser function (for testing, defaults to real parser)
        client: WikiClient instance (for testing, defaults to real client)
        now: Current UTC time for the cooling-off check (for testing)

    Returns:
        Exit code (0=success, 1=failure)
    """
    if parse_page is None:
        parse_page = default_parse_page
    if now is None:
        now = datetime.now(timezone.utc)

    # Initialize client
    if client is None:
        client = WikiClient(min_interval=min_interval)

    # Discover pages
    logger.info("Discovering pages...")
    overrides_path = Path(__file__).parent / "overrides" / "passports.json"
    pages = get_pages(client, state_dir, overrides_path, refresh=refresh_pages)

    # Filter to mapped pages
    mapped_pages = [p for p in pages if p["passport"] is not None]
    unmapped_pages = [p for p in pages if p["passport"] is None]

    logger.info(f"Found {len(pages)} pages, {len(mapped_pages)} mapped")

    # Filter by --only
    if only:
        only_set = set(only)
        mapped_pages = [p for p in mapped_pages if p["passport"] in only_set]
        logger.info(f"Filtered to {len(mapped_pages)} pages (--only)")

    # Load stored revisions
    stored_revisions = load_revisions_state(state_dir)
    # Passports with held rows are reparsed every run (their stored revision is current)
    held_state, held_corrupt = load_held_state(state_dir)

    # Get revision info for all pages and template
    logger.info("Fetching revision info...")
    titles = [p["title"] for p in mapped_pages]

    # Add template title
    titles.append(TEMPLATE_TITLE)

    revision_info = client.revisions(titles)

    # --force reparses everything and bypasses the safety thresholds; a template or
    # parser change only reparses, so its effects still go through the thresholds
    reparse_all = force

    # Check if template changed and if any pages need parsing
    template_revid = None
    if TEMPLATE_TITLE in revision_info:
        template_revid = revision_info[TEMPLATE_TITLE]["revid"]
        stored_template_revid = stored_revisions.get("_template", {}).get("revid")

        if stored_template_revid is not None and template_revid != stored_template_revid:
            logger.info("Template changed - will reparse all pages")
            reparse_all = True

    # No unmapped_seen.json yet (first run after deploy): reparse every page so the baseline
    # covers all passports, not just the changed ones. This goes through the thresholds and
    # the hold (it is not --force). An unreadable file on a full run is backed up and treated
    # the same way (self-heal, alerted once). A partial run never baselines or rebuilds.
    seen_loaded = load_unmapped_seen(state_dir)
    unmapped_rebuilt = False
    if not only:
        if seen_loaded[1]:
            backup_corrupt(state_dir)
            unmapped_rebuilt = True
            seen_loaded = (None, False)
        if seen_loaded[0] is None:
            logger.info("No usable unmapped_seen.json - will reparse all pages for a complete baseline")
            reparse_all = True

    # Check if parser code changed
    current_parser_fingerprint = compute_parser_fingerprint()
    stored_parser_fingerprint = stored_revisions.get("_parser", {}).get("fingerprint")

    # A missing fingerprint (state written before fingerprints existed) also forces a reparse
    if stored_revisions and current_parser_fingerprint != stored_parser_fingerprint:
        logger.info("Parser code changed - will reparse all pages")
        reparse_all = True

    # Determine if any pages will be parsed
    any_pages_to_parse = False
    for page_info in mapped_pages:
        title = page_info["title"]
        if title in revision_info:
            revid = revision_info[title]["revid"]
            if is_cooling_off(page_info["passport"], revid, revision_info[title]["timestamp"],
                              stored_revisions, data_dir, now):
                continue
            if (needs_update(page_info["passport"], revid, stored_revisions, data_dir, reparse_all)
                    or held_state.get(page_info["passport"])):
                any_pages_to_parse = True
                break

    # Fetch template if any pages will be parsed
    template_wikitext = None
    transclusions = {}
    if any_pages_to_parse and TEMPLATE_TITLE in revision_info:
        logger.info("Fetching template...")
        template_wikitext, _ = client.page_wikitext(TEMPLATE_TITLE)

        transclusions = parse_template(template_wikitext)

        # The global markers say "every page was reparsed with this template/parser".
        # Only a full run (no --only) may claim that. Pages that fail or are blocked
        # have their stored revision dropped below, so they are retried next run.
        if not only:
            stored_revisions["_template"] = {
                "revid": template_revid,
                "timestamp": revision_info[TEMPLATE_TITLE]["timestamp"]
            }

    if any_pages_to_parse and not only:
        stored_revisions["_parser"] = {
            "fingerprint": current_parser_fingerprint
        }

    # Load all existing passport files first (so --only and failures don't lose data)
    passport_metadata, all_passports_data = load_all_existing_passports(data_dir)

    # Process each passport
    results = {
        "pages_found": len(pages),
        "pages_mapped": len(mapped_pages),
        "pages_unmapped": unmapped_pages,
        "pages_parsed": 0,
        "pages_skipped_unchanged": 0,
        "rows": 0,
        "blocked": [],
        "failed": [],
        "deferred": [],
        "held": [],
        "unmapped_statuses": [],
        "unmapped_destinations": [],
        "new_unmapped": {"statuses": [], "destinations": [], "pages": []},
        "accepted_after_block": [],
        "unmapped_seen_corrupt": False,
        "unmapped_seen_rebuilt": unmapped_rebuilt,
        "changes": 0
    }

    all_changes = []
    blocked_passports = {}
    stale_now: dict[str, dict[str, Any]] = {}
    stale_previous = load_stale_state(state_dir)
    held_new = {iso2: dict(entries) for iso2, entries in held_state.items()}
    exit_code = 0

    # Load schema
    schema_path = Path(__file__).parent / "schema" / "passport.schema.json"
    schema = load_schema(schema_path)

    for page_info in mapped_pages:
        iso2 = page_info["passport"]
        title = page_info["title"]

        # Check if we have revision info
        if title not in revision_info:
            logger.warning(f"{iso2}: No revision info, skipping")
            results["failed"].append({
                "passport": iso2,
                "reason": "no revision info"
            })
            stale_now[iso2] = {"reason": "failed", "latest_seen_revision": None}
            stored_revisions.pop(iso2, None)
            exit_code = 1
            continue

        revid = revision_info[title]["revid"]
        timestamp = revision_info[title]["timestamp"]

        # Cooling-off: keep existing data and the stored revision so the next run retries.
        # (--force does not bypass this; deferral only ever applies to changed pages.)
        if is_cooling_off(iso2, revid, timestamp, stored_revisions, data_dir, now):
            logger.info(f"{iso2}: Latest revision {revid} is under {COOLING_OFF_HOURS}h old, deferred")
            results["deferred"].append({"passport": iso2, "revid": revid, "timestamp": timestamp})
            stale_now[iso2] = {"reason": "cooling_off", "latest_seen_revision": revid}
            continue

        # Check if update needed
        if (not needs_update(iso2, revid, stored_revisions, data_dir, reparse_all)
                and not held_state.get(iso2)):
            logger.info(f"{iso2}: Unchanged, skipping")
            results["pages_skipped_unchanged"] += 1
            # Data already loaded, just ensure metadata is current
            # (it was loaded from the file, which has correct info)
            continue

        logger.info(f"{iso2}: Parsing {title}...")

        try:
            # Fetch page
            wikitext, page_revid = client.page_wikitext(title)

            # Parse page
            parse_result = parse_page(
                wikitext,
                passport=iso2,
                title=title,
                revid=page_revid,
                transclusions=transclusions
            )

            # Collect unmapped items
            results["unmapped_statuses"].extend(parse_result.unmapped_statuses)
            results["unmapped_destinations"].extend(parse_result.unmapped_destinations)

            # Load previous data
            previous_data = load_previous_passport(data_dir, iso2)

            # Hold flips to visa_free (before check_safety, so held rows do not count
            # toward the change cap). --force does not bypass this.
            records, passport_held, held_rows = apply_hold(
                parse_result.records,
                previous_data["records"] if previous_data else None,
                {} if held_corrupt else held_state.get(iso2),
                now)

            # Format passport data
            passport_data = format_passport_data(
                passport=iso2,
                title=title,
                revid=page_revid,
                timestamp=timestamp,
                records=records
            )

            # Validate
            validate_passport_file(passport_data, schema)

            # Check for zero records on first run
            if len(parse_result.records) == 0 and previous_data is None:
                logger.warning(f"{iso2}: FAILED - no rows parsed (new page)")
                results["failed"].append({
                    "passport": iso2,
                    "reason": "no rows parsed (new page)"
                })
                stale_now[iso2] = {"reason": "failed", "latest_seen_revision": revid}
                stored_revisions.pop(iso2, None)
                # Don't write file, don't change exit code, keep going
                continue

            # Check safety
            is_safe, reason = check_safety(
                passport_data,
                previous_data,
                max_status_changes,
                max_record_drop_pct
            )
            # Zero rows where rows existed stays a hard failure even with --force
            if force and not is_safe and len(parse_result.records) > 0:
                logger.warning(f"{iso2}: safety check bypassed by --force ({reason})")
                is_safe, reason = True, None
                # Held rows must not be released on timers that ran before/during the block:
                # hold again with no entries, so each flip waits HOLD_DAYS from today
                records, passport_held, held_rows = apply_hold(
                    parse_result.records, previous_data["records"], {}, now)
                passport_data = format_passport_data(
                    passport=iso2, title=title, revid=page_revid,
                    timestamp=timestamp, records=records)
                validate_passport_file(passport_data, schema)

            block_kind, block_sig = block_signature(reason, passport_data, previous_data)
            if not is_safe and should_accept_block(stale_previous.get(iso2), block_sig, block_kind, now):
                runs = stale_previous[iso2]["blocked_runs"] + 1
                changed_rows = len(status_change_rows(passport_data, previous_data))
                logger.warning(f"{iso2}: ACCEPTED after {runs} blocked runs with the same "
                               f"{changed_rows} changed rows ({reason})")
                results["accepted_after_block"].append(
                    {"passport": iso2, "runs": runs, "changed_rows": changed_rows, "reason": reason})
                is_safe, reason = True, None

            if not is_safe:
                # Zero records where previous had records is FAILED (exit 1), not blocked
                if reason and reason.startswith("zero records"):
                    logger.error(f"{iso2}: FAILED - {reason}")
                    results["failed"].append({
                        "passport": iso2,
                        "reason": reason
                    })
                    stale_now[iso2] = {"reason": "failed", "latest_seen_revision": revid}
                    stored_revisions.pop(iso2, None)
                    exit_code = 1
                    # Keep old file unchanged (already loaded in index/all)
                    continue

                # Other safety violations are blocked (exit 0)
                logger.warning(f"{iso2}: BLOCKED - {reason}")
                results["blocked"].append({
                    "passport": iso2,
                    "reason": reason
                })
                # A blocked passport's hold timers restart on the first run it is published again
                held_new.pop(iso2, None)
                stale_now[iso2] = {"reason": "blocked", "latest_seen_revision": revid,
                                   "blocked_signature": block_sig, "blocked_reason_kind": block_kind}
                stored_revisions.pop(iso2, None)
                blocked_passports[iso2] = {
                    "title": title,
                    "revid": revid,
                    "timestamp": timestamp,
                    "record_count": len(parse_result.records)
                }

                # Keep previous data in index and all.json (already loaded)

                continue

            # Commit the hold decision only for a passport that goes through
            if passport_held:
                held_new[iso2] = passport_held
            else:
                held_new.pop(iso2, None)
            for row in held_rows:
                logger.info(f"{iso2}: HELD {row['destination']} {row['area'] or ''}: "
                            f"{row['published_status']} -> {row['held_status']} "
                            f"(first seen {row['first_seen']})")
                results["held"].append({"passport": iso2, **row})

            # Get changes for changelog
            changes = get_changes_for_changelog(passport_data, previous_data)
            all_changes.extend(changes)
            results["changes"] += len(changes)

            # Write passport file
            changed = write_passport_file(data_dir, passport_data, previous_data)

            # Index and all.json must mirror the file on disk. If only
            # provenance moved, the old file (with its old revision) stays, so
            # take metadata and records from it; last_changed does not move.
            if changed or previous_data is None:
                passport_metadata[iso2] = {
                    "title": title,
                    "revid": page_revid,
                    "timestamp": timestamp,
                    "record_count": len(passport_data["records"]),
                    "last_changed": passport_data["generated_at"]
                }
                all_passports_data[iso2] = passport_data["records"]
            else:
                passport_metadata[iso2] = {
                    "title": previous_data["source_title"],
                    "revid": int(previous_data["source_revision"]),
                    "timestamp": previous_data["source_timestamp"],
                    "record_count": len(previous_data["records"]),
                    "last_changed": previous_data.get(
                        "generated_at", previous_data["source_timestamp"]
                    )
                }
                all_passports_data[iso2] = previous_data["records"]
            results["pages_parsed"] += 1

            # Update stored revisions (advance even if the file was not
            # rewritten, so the page is not refetched until it changes again)
            stored_revisions[iso2] = {
                "revid": page_revid,
                "timestamp": timestamp
            }
            if held_corrupt and held_rows:
                # The hold entry cannot be saved: retry next run (as blocked pages do) so the
                # flip is not lost once held.json is repaired. The published file still exists,
                # so the hold still applies on the retry.
                stored_revisions.pop(iso2, None)

            logger.info(f"{iso2}: Completed - {len(parse_result.records)} records")

        except Exception as e:
            logger.error(f"{iso2}: FAILED - {e}", exc_info=True)
            results["failed"].append({
                "passport": iso2,
                "reason": str(e)
            })
            stale_now[iso2] = {"reason": "failed", "latest_seen_revision": revid}
            stored_revisions.pop(iso2, None)
            exit_code = 1

    # Check for passports whose pages vanished from category
    mapped_iso2s = {p["passport"] for p in pages if p["passport"] is not None}
    for iso2 in list(passport_metadata.keys()):
        if iso2 not in mapped_iso2s:
            # Page vanished but we have data - keep it with a warning
            logger.warning(f"{iso2}: Page vanished from category, keeping existing data")

    # Calculate total rows from all passport data
    results["rows"] = sum(len(records) for records in all_passports_data.values())

    # Unmapped items not seen on an earlier run (alerted on; see alerts.py)
    results["new_unmapped"] = track_unmapped(results, state_dir, only=bool(only), loaded=seen_loaded)

    # Save revisions state
    save_revisions_state(state_dir, stored_revisions)
    if not held_corrupt:  # never overwrite an unreadable file: it is left for a human to fix
        save_held_state(state_dir, {iso2: e for iso2, e in held_new.items() if iso2 in mapped_iso2s})

    # Track how many runs in a row each passport has been stale
    stale_state = update_stale_state(
        stale_previous, stale_now,
        processed={p["passport"] for p in mapped_pages}, known=mapped_iso2s,
        today=now.astimezone(timezone.utc).date().isoformat())
    passports_stale = [
        {
            "passport": iso2,
            "reason": entry["reason"],
            "latest_seen_revision": entry["latest_seen_revision"],
            "data_revision": passport_metadata[iso2]["revid"] if iso2 in passport_metadata else None,
            "consecutive_runs": entry["consecutive_runs"],
        }
        for iso2, entry in stale_state.items()
    ]
    status = build_status(now, len(passport_metadata), passports_stale)
    validate_status_file(status, load_schema(Path(__file__).parent / "schema" / "status.schema.json"))
    save_stale_state(state_dir, stale_state)

    # Write output files
    logger.info("Writing output files...")
    write_index_json(data_dir, passport_metadata, blocked_passports)
    write_all_json(data_dir, all_passports_data)
    if not only:
        # A partial (--only) run must not refresh last_checked_at for the whole dataset
        write_status_json(data_dir, status)
    try:
        write_csv_exports(data_dir, all_passports_data)
    except Exception as e:
        # Keep going so the changelog/report below are still written
        logger.error(f"CSV export failed: {e}")
        exit_code = 1
    write_changelog(out_dir, all_changes)
    write_report(out_dir, results)
    write_summary_json(out_dir, results)

    if results["deferred"]:
        logger.info("Deferred (cooling-off): " + ", ".join(d["passport"] for d in results["deferred"]))
    if results["held"]:
        logger.info(f"Held flips to visa_free ({len(results['held'])}): "
                    + ", ".join(f"{h['passport']}>{h['destination']}" for h in results["held"]))
    logger.info(f"Pipeline complete - {results['pages_parsed']} parsed, "
                f"{len(results['deferred'])} deferred, {results['rows']} rows")

    long_blocked = sorted(e["passport"] for e in status["passports_stale"]
                          if e["reason"] == "blocked" and e["consecutive_runs"] >= BLOCKED_ALERT_RUNS)
    if long_blocked:
        logger.error(f"Blocked by safety thresholds for {BLOCKED_ALERT_RUNS}+ runs in a row: "
                     + ", ".join(long_blocked))
        exit_code = 1

    if held_corrupt:
        logger.error("state/held.json is unreadable and was left untouched; fix or delete it. "
                     "Flips to visa_free are held until then")
        exit_code = 1

    return exit_code

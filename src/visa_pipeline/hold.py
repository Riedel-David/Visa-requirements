"""Hold single-row flips to ``visa_free`` before they are published.

A lone Wikipedia edit can turn a restrictive row into ``visa_free``. Row-count
guards do not see that, so such a flip is held: the previously published record
stays, and the new value is only released once the same value has been seen for
``HOLD_DAYS``. The state lives in ``state/held.json``:
``{iso2: {"DEST|AREA": {held_status, published_status, first_seen}}}``.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

HOLD_DAYS = 7
HELD_TARGET = "visa_free"
# Every status more restrictive than visa_free. 'special' has no ordering and is never held.
HELD_FROM = frozenset({
    "visa_on_arrival", "eta", "evisa", "visa_required",
    "permit_required", "admission_refused", "travel_ban",
})
# Statuses that are never the source of a held flip. A test forces a decision for new statuses.
HOLD_EXCLUDED = frozenset({"visa_free", "special"})


def hold_key(destination: str, area: str | None) -> str:
    return f"{destination}|{area or ''}"


def _parse_first_seen(value: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def apply_hold(
    new_records: list[dict[str, Any]],
    previous_records: list[dict[str, Any]] | None,
    entries: dict[str, dict[str, str]] | None,
    now: datetime,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]], list[dict[str, Any]]]:
    """Decide which flipped rows to hold.

    Returns (records to publish, new held entries for this passport, held rows).
    Without previous published records (first-ever parse) nothing is held.
    Entries that no longer match a flipping row are dropped.
    """
    if not previous_records:
        return new_records, {}, []
    entries = entries or {}
    old_status = {hold_key(r["destination"], r.get("area")): r for r in previous_records}
    out: list[dict[str, Any]] = []
    new_entries: dict[str, dict[str, str]] = {}
    held_rows: list[dict[str, Any]] = []
    for rec in new_records:
        key = hold_key(rec["destination"], rec.get("area"))
        old = old_status.get(key)
        if (old is None or rec["status"] != HELD_TARGET or old["status"] not in HELD_FROM):
            out.append(rec)
            continue
        entry = entries.get(key)
        first_seen = None
        if (entry and entry.get("held_status") == rec["status"]
                and entry.get("published_status") == old["status"]):
            first_seen = _parse_first_seen(entry.get("first_seen"))
        if first_seen is not None and now - first_seen >= timedelta(days=HOLD_DAYS):
            logger.info(f"{rec['destination']}|{rec.get('area') or ''}: hold released "
                        f"({old['status']} -> {rec['status']})")
            out.append(rec)
            continue
        seen = entry["first_seen"] if first_seen is not None else now.astimezone(timezone.utc).date().isoformat()
        new_entries[key] = {"held_status": rec["status"], "published_status": old["status"],
                            "first_seen": seen}
        held_rows.append({"destination": rec["destination"], "area": rec.get("area"),
                          "published_status": old["status"], "held_status": rec["status"],
                          "first_seen": seen})
        out.append(old)
    return out, dict(sorted(new_entries.items())), held_rows

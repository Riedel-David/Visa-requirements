"""Alert on unmapped items that were not seen on an earlier run.

About 70 distinct unmapped status texts are steady state, so "any unmapped" would
fire every week. ``state/unmapped_seen.json`` remembers every unmapped status text,
destination name and page title seen so far (sorted lists ``statuses``,
``destinations``, ``pages``); only items outside that set are reported as new.
The set never shrinks, so a recurring item alerts once.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SEEN_FILE = "unmapped_seen.json"
KEYS = ("statuses", "destinations", "pages")
# At most this many items per category are listed in report.md (the summary keeps all)
REPORT_CAP = 50

Seen = dict[str, set[str]]


def md_code(text: Any) -> str:
    """Text for inside a code span: no backtick (cannot close the span) and no line break.
    Nothing is entity-escaped (entities show literally in a code span)."""
    out = str(text)
    for ch in ("`", "\r", "\n"):
        out = out.replace(ch, " ")
    return out


def md_item(text: Any) -> str:
    """Make Wikipedia-sourced text safe to put in running markdown (report.md, the step
    summary): no code span, no line break, no live @mention, #123 reference, link,
    autolink or emphasis."""
    out = md_code(text).replace("&", "&amp;")
    out = re.sub(r"#(?=\d)", "&#35;", out)  # before other entities are inserted (they contain '#')
    for ch, ent in (("<", "&lt;"), (">", "&gt;"), ("@", "&#64;"), ("[", "&#91;"), ("]", "&#93;"),
                    ("*", "&#42;"), ("_", "&#95;"), ("|", "&#124;"), ("~", "&#126;")):
        out = out.replace(ch, ent)
    out = re.sub(r"(?i)(www)\.", r"\1&#46;", out)  # GFM extended www autolink
    return out.replace("://", "&#58;//")


def collect_unmapped(results: dict[str, Any]) -> Seen:
    """Distinct unmapped items of this run: normalised status text, destination name, page title."""
    return {
        "statuses": {" ".join(str(i["raw_status"]).split()) for i in results["unmapped_statuses"]},
        "destinations": {str(i["destination_name"]) for i in results["unmapped_destinations"]},
        "pages": {str(p["title"]) for p in results["pages_unmapped"]},
    }


def load_unmapped_seen(state_dir: Path) -> tuple[Seen | None, bool]:
    """Returns (seen, corrupt). A missing file is (None, False); an unreadable one (None, True)."""
    path = state_dir / SEEN_FILE
    if not path.exists():
        return None, False
    try:
        with open(path) as f:
            data = json.load(f)
        if not isinstance(data, dict) or not all(
                isinstance(data.get(k, []), list) and all(isinstance(i, str) for i in data.get(k, []))
                for k in KEYS):
            raise ValueError("unexpected structure")
        return {k: set(data.get(k, [])) for k in KEYS}, False
    except (OSError, ValueError) as e:
        logger.error(f"state/{SEEN_FILE} unreadable ({e}); left untouched, reporting all unmapped items as new")
        return None, True


def save_unmapped_seen(state_dir: Path, seen: Seen) -> None:
    """Save the seen sets (deterministic, sorted)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / SEEN_FILE, "w") as f:
        json.dump({k: sorted(seen[k]) for k in KEYS}, f, indent=2, ensure_ascii=False)
        f.write("\n")


def diff_unmapped(current: Seen, seen: Seen) -> dict[str, list[str]]:
    return {k: sorted(current[k] - seen[k]) for k in KEYS}


def capped(items: list[str], cap: int = REPORT_CAP) -> tuple[list[str], int]:
    """(first ``cap`` items, number left out)."""
    return items[:cap], max(0, len(items) - cap)


def backup_corrupt(state_dir: Path) -> None:
    """Keep an unreadable seen file as state/unmapped_seen.json.corrupt (gitignored)."""
    src = state_dir / SEEN_FILE
    try:
        shutil.copyfile(src, src.with_name(SEEN_FILE + ".corrupt"))
    except OSError as e:
        logger.error(f"could not back up unreadable {SEEN_FILE}: {e}")


def track_unmapped(results: dict[str, Any], state_dir: Path, only: bool,
                   loaded: tuple[Seen | None, bool] | None = None) -> dict[str, list[str]]:
    """Return the unmapped items not seen before and persist the grown set.

    ``loaded`` is the already loaded (seen, corrupt) pair. No file yet = baseline: stored
    (full runs only), nothing reported. A partial (--only) run may add items but never
    baselines. When still unreadable here (only a partial run gets this far: a full run
    backs the file up and rebuilds it first) it is not overwritten and everything counts
    as new (an alert beats silence).
    """
    current = collect_unmapped(results)
    seen, corrupt = loaded if loaded is not None else load_unmapped_seen(state_dir)
    results["unmapped_seen_corrupt"] = corrupt
    if corrupt:
        return diff_unmapped(current, {k: set() for k in KEYS})
    if seen is None:
        if only:
            logger.info("No unmapped_seen.json yet; partial run does not baseline it")
        else:
            logger.info("No unmapped_seen.json yet: storing the current unmapped items as baseline, no alert")
            save_unmapped_seen(state_dir, current)
        return {k: [] for k in KEYS}
    new = diff_unmapped(current, seen)
    if any(new.values()):
        save_unmapped_seen(state_dir, {k: seen[k] | current[k] for k in KEYS})
        logger.warning("New unmapped items: " + "; ".join(f"{len(v)} {k}" for k, v in new.items() if v))
    return new

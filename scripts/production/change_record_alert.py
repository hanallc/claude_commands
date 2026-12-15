"""List 2607 plan A: one alert while a finished change on main is missing from its List item.

The count runs at the end of each merge tool (merge_checkpoint, gate.py, fast_track) and in the nightly run.
A change counts only when nate cannot check it: it has a visible change and no entry on its item.
A record that waits for its reviewer, and a delivery that needs no entry, do not count.
The holder of the change-record-alerts duty gets one alert for each new missing change. A clean count clears it.
While the alert is active, the Studio page shows one line that names the holder.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from collections.abc import Collection
from dataclasses import dataclass
from typing import TypedDict, cast

from scripts.alerts import switch
from scripts.lib import atomic_file, conf, unit_runs
from scripts.production import change_review, duty_alert, merge_records, staff, unrouted_alert

# The Change record row on the Alerts page (scripts/alerts/registry.py).
CHANGE_RECORD_ALERT = 72
STATE_FILE = "change_record_alert.json"


class _State(TypedDict):
    key: str
    lines: list[str]
    changes: int
    items: list[str]
    holder: str
    sent: bool


@dataclass(frozen=True)
class _Missing:
    """One finished change that is missing from one List item."""
    item: str
    merge: str
    words: str

    def line(self) -> str:
        return f"{self.item.removeprefix('L')} {self.merge[:10]} {self.words}"


def state_path() -> Path:
    return unit_runs.history_root() / STATE_FILE


def _read() -> _State | None:
    try:
        return cast(_State, json.loads(state_path().read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def _missing(repo: Path, result: merge_records.Count, published: Collection[tuple[str, str]]) -> list[_Missing]:
    """The changes that nate cannot check on their item, in a fixed order, so one set gives one key."""
    found = [_Missing(row.item, row.merge, row.words()) for row in result.not_added]
    found.extend(_Missing(item, delivery.commit, delivery.subject) for delivery in result.missing
                 for item in merge_records.unchecked(repo, delivery, published))
    return sorted(found, key=lambda row: (row.merge, row.item))


def check(repo: Path) -> None:
    """Count the deliveries since the configured date; send the alert once for each new set of problems.

    A fault is named on stderr and never stops the merge tool that called it.
    """
    try:
        _check(repo)
    except (OSError, RuntimeError, subprocess.SubprocessError, conf.Unusable, merge_records.MergeRecordRefused,
            change_review.ChangeReviewError) as error:
        print("change record alert: " + " ".join(str(error).splitlines()), file=sys.stderr)


def _check(repo: Path) -> None:
    settings = conf.read("change_review")
    since = settings.value("change_record_count_since", str, allow_blank=True)
    if not since:
        return
    published = change_review.entry_keys()
    result = merge_records.count(repo, since, published=published,
                                 wait=timedelta(minutes=settings.whole("entry_main_wait_minutes")))
    missing = _missing(repo, result, published)
    if not missing:
        state_path().unlink(missing_ok=True)
        return
    lines = [row.line() for row in missing]
    key = hashlib.sha256("\n".join(lines).encode()).hexdigest()
    saved = _read()
    if saved is not None and saved["key"] == key and saved["sent"]:
        return
    recipient = duty_alert.configured(settings, "change_record_alert_recipient")
    member = staff.snapshot().by_id(recipient.staff_id)
    # A new alert goes only for a new missing change; a smaller set of the same changes updates the Studio line.
    known = saved is not None and saved["sent"] and set(lines) <= set(saved.get("lines", []))
    changes = len({row.merge for row in missing})
    items = sorted({row.item.removeprefix("L") for row in missing}, key=lambda item: (len(item), item))
    state: _State = {"key": key, "lines": lines, "changes": changes, "items": items,
                     "holder": member.name if member else str(recipient.staff_id), "sent": known}
    atomic_file.write_text_atomic(state_path(), json.dumps(state) + "\n")
    if known:
        return
    if not switch.allowed(CHANGE_RECORD_ALERT):
        return
    message = "\n".join((f"{_changes_words(changes)} missing from their List items (List 2607):", *lines))
    unrouted_alert.send_message(recipient.address, Path(__file__).stem, recipient.message(message))
    atomic_file.write_text_atomic(state_path(), json.dumps({**state, "sent": True}) + "\n")


def _changes_words(changes: int) -> str:
    return "A finished change is" if changes == 1 else f"{changes} finished changes are"


def studio_line() -> str:
    """The Studio words while the alert is active; empty when the count is clean or the alert is off."""
    saved = _read()
    if saved is None or not switch.allowed(CHANGE_RECORD_ALERT):
        return ""
    changes = saved.get("changes", 0)
    if not changes:
        return ""
    items = saved.get("items", [])
    numbers = f" ({', '.join(items)})" if items else ""
    if changes == 1:
        words = f"A finished change is missing from its List item{numbers}, so you cannot check it there."
    else:
        words = f"{changes} finished changes are missing from their List items{numbers}, so you cannot check them there."
    return f"{words} {saved['holder']} is fixing this."


def main(argv: list[str]) -> int:
    """The nightly run: check the repo named, or this checkout."""
    check(Path(argv[0]) if argv else Path(__file__).resolve().parents[2])
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

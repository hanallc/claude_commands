"""List 2607 plan A: one alert while a finished change on main is missing from its List item.

The count runs at the end of each merge tool (merge_checkpoint, gate.py, fast_track) and in the nightly run.
A change counts only when nate cannot check it: it has a visible change and no entry on its item.
A record that waits for its reviewer, and a delivery that needs no entry, do not count.
The holder of the change-record-alerts duty gets one alert for each new missing change: a change that clears and
comes back sends no second alert. With no duty holder nothing is sent; stderr names the missing duty.
While a change is missing, the Studio page shows one line that names the holder. A clean count clears it.
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from collections.abc import Collection
from dataclasses import dataclass
from typing import TypedDict, cast

from scripts.alerts import switch
from scripts.lib import atomic_file, conf, file_lock, unit_runs
from scripts.production import change_review, duty_alert, merge_records, staff, unrouted_alert

# The Change record row on the Alerts page (scripts/alerts/registry.py).
CHANGE_RECORD_ALERT = 72
STATE_FILE = "change_record_alert.json"


class _State(TypedDict):
    lines: list[str]
    changes: int
    items: list[str]
    holder: str
    # Each change (item and merge) that an alert named; it stays after a clean count.
    alerted: list[str]


@dataclass(frozen=True)
class _Missing:
    """One finished change that is missing from one List item."""
    item: str
    merge: str
    words: str

    def line(self) -> str:
        return f"{self.item.removeprefix('L')} {self.merge[:10]} {self.words}"

    def identity(self) -> str:
        return f"{self.item} {self.merge[:10]}"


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
    """Count the finished changes since the configured date; send the alert once for each new missing change.

    A fault is named on stderr and never stops the merge tool that called it.
    """
    try:
        _check(repo)
    except (OSError, RuntimeError, ValueError, LookupError, subprocess.SubprocessError, conf.Unusable,
            merge_records.MergeRecordRefused, change_review.ChangeReviewError) as error:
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
    recipient = duty_alert.configured(settings, "change_record_alert_recipient")
    # Two merge tools can end at once: one lock keeps one alert for one change.
    with file_lock.exclusive(state_path().with_suffix(".lock")):
        _update(missing, recipient)


def _update(missing: list[_Missing], recipient: duty_alert.Recipient) -> None:
    saved = _read()
    alerted = set(saved.get("alerted", [])) if saved is not None else set[str]()
    member = staff.snapshot().by_id(recipient.staff_id) if recipient.missing_duty is None else None
    changes = len({row.merge for row in missing})
    state: _State = {"lines": [row.line() for row in missing], "changes": changes,
                     "items": sorted({row.item.removeprefix("L") for row in missing}, key=lambda item: (len(item), item)),
                     "holder": member.name if member else "", "alerted": sorted(alerted)}
    atomic_file.write_text_atomic(state_path(), json.dumps(state) + "\n")
    new = [row for row in missing if row.identity() not in alerted]
    if not new or not switch.allowed(CHANGE_RECORD_ALERT):
        return
    if recipient.missing_duty is not None:
        print(f"change record alert: no staff row holds {recipient.missing_duty}; nothing was sent", file=sys.stderr)
        return
    message = "\n".join((f"{_changes_words(changes)} missing from their List items (List 2607):", *state["lines"]))
    unrouted_alert.send_message(recipient.address, Path(__file__).stem, message)
    state["alerted"] = sorted(alerted | {row.identity() for row in missing})
    atomic_file.write_text_atomic(state_path(), json.dumps(state) + "\n")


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
    holder = saved.get("holder", "")
    return f"{words} {holder} is fixing this." if holder else words


def main(argv: list[str]) -> int:
    """The nightly run: check the repo named, or this checkout."""
    check(Path(argv[0]) if argv else Path(__file__).resolve().parents[2])
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

"""List 2607 plan A: one alert while a delivery to main lacks its record or its entry on the List item.

The count runs at the end of each merge tool (merge_checkpoint, gate.py, fast_track) and in the nightly run.
The holder of the change-record-alerts duty gets one alert for each new set of problems. A clean count clears it.
While the alert is active, the Studio page shows one line that names the holder.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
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
    problems: int
    items: list[str]
    holder: str
    sent: bool


def state_path() -> Path:
    return unit_runs.history_root() / STATE_FILE


def _read() -> _State | None:
    try:
        return cast(_State, json.loads(state_path().read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def _problems(result: merge_records.Count) -> list[str]:
    """The report lines that name a problem, in a fixed order, so one set of problems gives one key."""
    return sorted(merge_records.report(result)[1:])


def _items(repo: Path, result: merge_records.Count) -> list[str]:
    """The List item numbers of the changes that have a problem, as nate reads them (2608, not L2608)."""
    named = {row.item for row in (*result.unresolved, *result.not_added, *result.off_main)}
    for row in result.missing:
        message = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%B", row.commit], capture_output=True,
                                 text=True, check=False).stdout
        named.update(merge_records.resolve_items("", [message], [row.subject]))
    return sorted({item.removeprefix("L") for item in named}, key=lambda item: (len(item), item))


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
    result = merge_records.count(repo, since, published=change_review.entry_keys(),
                                 wait=timedelta(minutes=settings.whole("entry_main_wait_minutes")))
    if not result.bad():
        state_path().unlink(missing_ok=True)
        return
    lines = _problems(result)
    key = hashlib.sha256("\n".join(lines).encode()).hexdigest()
    saved = _read()
    if saved is not None and saved["key"] == key and saved["sent"]:
        return
    recipient = duty_alert.configured(settings, "change_record_alert_recipient")
    member = staff.snapshot().by_id(recipient.staff_id)
    # A new alert goes only for a new missing change; a smaller set of the same problems updates the Studio line.
    known = saved is not None and saved["sent"] and set(lines) <= set(saved.get("lines", []))
    state: _State = {"key": key, "lines": lines, "problems": result.bad(), "items": _items(repo, result),
                     "holder": member.name if member else str(recipient.staff_id), "sent": known}
    atomic_file.write_text_atomic(state_path(), json.dumps(state) + "\n")
    if known:
        return
    if not switch.allowed(CHANGE_RECORD_ALERT):
        return
    message = "\n".join((f"Changes are not added to their items (List 2607): {result.bad()} problem(s)", *lines,
                          f"Check: merge_records.py count --since {settings.text('change_record_count_since')}"))
    unrouted_alert.send_message(recipient.address, Path(__file__).stem, recipient.message(message))
    atomic_file.write_text_atomic(state_path(), json.dumps({**state, "sent": True}) + "\n")


def studio_line() -> str:
    """The Studio words while the alert is active; empty when the count is clean or the alert is off."""
    saved = _read()
    if saved is None or not switch.allowed(CHANGE_RECORD_ALERT):
        return ""
    items = saved.get("items", [])
    numbers = f" ({', '.join(items)})" if items else ""
    if saved["problems"] == 1:
        words = f"A finished change is missing from its List item{numbers}, so you cannot check it there."
    else:
        words = f"{saved['problems']} finished changes are missing from their List items{numbers}, so you cannot check them there."
    return f"{words} {saved['holder']} is fixing this."


def main(argv: list[str]) -> int:
    """The nightly run: check the repo named, or this checkout."""
    check(Path(argv[0]) if argv else Path(__file__).resolve().parents[2])
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

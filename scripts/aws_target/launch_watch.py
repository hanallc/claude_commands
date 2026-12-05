"""Save one open cause for each non-capacity refusal in the AWS launch journal."""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast
from uuid import uuid4

from scripts.alerts import switch
from scripts.build_queue import snapshot_codec
from scripts.build_targets.target_config import ssh_target_state_directory
from scripts.buildlog import store
from scripts.lib import conf
from scripts.lib.atomic_file import write_locked_atomic
from scripts.lib.display_text import display_field
from scripts.lib.file_lock import LockResult, exclusive
from scripts.message import send_budget, send_result
from scripts.message.session_send import session_send_argv

ALERT = 70
CONFIG = "launch_watch"
RECEIVER = "receiver"
JOURNAL = "cloud-gate-launches.jsonl"
PROBLEMS = "aws-launch-problems.json"
PROBLEMS_LOCK = "aws-launch-problems.lock"
QUOTED_VALUE = re.compile(r"""(?<!\w)'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*" """, re.VERBOSE)
INTERRUPTIONS = re.compile(r"^Spot interruption on \d+ attempts;\s*")


class JournalPosition(TypedDict):
    device: int
    inode: int
    offset: int


class Mark(TypedDict):
    kind: Literal["bug", "duplicate"]
    item: str


class OpenCause(TypedDict):
    result: str
    error_code: str
    reason: str
    count: int
    first_at: float
    last_at: float
    steps: list[str]
    sample: dict[str, object]
    unit: NotRequired[str]
    mark: NotRequired[Mark]
    pending_notice: NotRequired[str]


class WatchState(TypedDict):
    journal: JournalPosition
    causes: dict[str, OpenCause]


def state_directory() -> Path:
    return ssh_target_state_directory("aws")


def read_state(directory: Path) -> WatchState:
    try:
        encoded = (directory / PROBLEMS).read_bytes()
    except FileNotFoundError:
        return {"journal": {"device": 0, "inode": 0, "offset": 0}, "causes": {}}
    return cast(WatchState, snapshot_codec.parse_snapshot_value(cast(object, json.loads(encoded)), WatchState))


def save_state(directory: Path, state: WatchState) -> None:
    """Save the journal position and one line per cause in one replacement."""
    records = ",\n".join(f"    {json.dumps(key)}: {json.dumps(cause)}" for key, cause in state["causes"].items())
    content = '{\n  "journal": ' + json.dumps(state["journal"]) + ',\n  "causes": {\n' + records + '\n  }\n}\n'
    write_locked_atomic(directory / PROBLEMS, content)


def _read_launches(path: Path, saved: JournalPosition) -> tuple[JournalPosition, list[dict[str, object]]]:
    try:
        with path.open("rb") as journal:
            fcntl.flock(journal.fileno(), fcntl.LOCK_SH)
            opened = os.fstat(journal.fileno())
            end = store.last_whole_row_end(journal)
            current = JournalPosition(device=opened.st_dev, inode=opened.st_ino, offset=end)
            same_file = (saved["device"], saved["inode"]) == (opened.st_dev, opened.st_ino)
            start = saved["offset"] if same_file and 0 <= saved["offset"] <= end else 0
            return current, list(store.whole_rows(journal, start))
    except FileNotFoundError:
        return saved, []


def _text(fields: dict[str, object], key: str) -> str:
    value = fields.get(key)
    return display_field(value) if isinstance(value, str) else ""


def _record_cause(causes: dict[str, OpenCause], row: dict[str, object],
                  capacity_codes: frozenset[str], notify: bool) -> None:
    result = _text(row, "result")
    if not result or result in ("launched", "finished"):
        return
    at = row.get("time")
    if not isinstance(at, (int, float)) or isinstance(at, bool) or not math.isfinite(at):
        return
    error_code, reason = _text(row, "error_code"), _text(row, "reason")
    if error_code in capacity_codes or INTERRUPTIONS.sub("", reason) in capacity_codes:
        return
    reason = QUOTED_VALUE.sub("<word>", reason)
    key = hashlib.sha256(json.dumps((result, error_code, reason)).encode()).hexdigest()
    recorded_job = row.get("gate_job")
    job = cast(dict[str, object], recorded_job) if isinstance(recorded_job, dict) else {}
    step = _text(job, "step") or _text(row, "step") or _text(row, "mode")
    if key in causes:
        cause = causes[key]
        cause["count"] += 1
        cause["first_at"] = min(cause["first_at"], at)
        cause["last_at"] = max(cause["last_at"], at)
        if step and step not in cause["steps"]:
            cause["steps"].append(step)
        return
    cause = OpenCause(result=result, error_code=error_code, reason=reason, count=1, first_at=at, last_at=at,
                      steps=[step] if step else [], sample=row)
    if unit := _text(job, "unit") or _text(row, "unit"):
        cause["unit"] = unit
    if notify:
        cause["pending_notice"] = f"aws-launch-problem-{uuid4()}"
    causes[key] = cause


def _notice(key: str, cause: OpenCause) -> str:
    reason = " · ".join(part for part in (cause["result"], cause["error_code"], cause["reason"]) if part)
    first = store.utc_iso(cause["first_at"])
    steps = ", ".join(cause["steps"]) or "none recorded"
    unit = f"Unit: {cause['unit']}\n" if "unit" in cause else ""
    return (f"AWS launch problem: {reason}\n"
            f"Cause key: {key}\nCount: {cause['count']}\nFirst: {first}\nSteps: {steps}\n"
            f"{unit}Sample: {json.dumps(cause['sample'], sort_keys=True)}\n")


def send_notice(receiver: str, text: str, key: str) -> bool:
    command = session_send_argv(receiver, sender="AWS launch watch", once_key=key)
    try:
        result = subprocess.run(command, input=text, text=True, capture_output=True,
                                timeout=send_budget.seconds(), check=False)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"AWS launch watch: message to {receiver} failed: {error}", file=sys.stderr)
        return False
    outcome = send_result.send_outcome(result.returncode, result.stdout)
    if isinstance(outcome, send_result.ConfirmedSendOutcome) and outcome.header.outcome in (
            "sent", "skipped", "queued", "kept"):
        return True
    print(f"AWS launch watch: message to {receiver} unconfirmed: {result.stdout.strip() or result.returncode}",
          file=sys.stderr)
    return False


def watch_once(directory: Path, *, send: Callable[[str, str, str], bool] = send_notice) -> None:
    """Read new rows and send the confirmed first notice for each open cause."""
    journal = directory / JOURNAL
    if not journal.is_file() and not (directory / PROBLEMS).is_file():
        return
    with exclusive(directory / PROBLEMS_LOCK, wait=False) as lock:
        if lock is LockResult.BUSY:
            return
        state = read_state(directory)
        position, rows = _read_launches(journal, state["journal"])
        if position == state["journal"] and not any("pending_notice" in cause for cause in state["causes"].values()):
            return
        settings = conf.read(CONFIG)
        receiver = settings.text(RECEIVER)
        capacity_codes = settings.value("capacity_codes", lambda value: frozenset(code.strip() for code in value.split(",")))
        notify = switch.allowed(ALERT)
        for row in rows:
            _record_cause(state["causes"], row, capacity_codes, notify)
        if position != state["journal"]:
            state["journal"] = position
            save_state(directory, state)
        for key, cause in state["causes"].items():
            if (pending := cause.get("pending_notice")) and (not notify or send(receiver, _notice(key, cause), pending)):
                del cause["pending_notice"]
                save_state(directory, state)

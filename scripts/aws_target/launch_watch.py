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
from collections import Counter
from collections.abc import Callable, Generator, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast
from uuid import uuid4

from scripts.alerts import switch
from scripts.aws_target import admin_secrets, run_cost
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
SEND_LOCK = "aws-launch-notices.lock"
EMPTY_ANCHOR = hashlib.sha256().hexdigest()
QUOTED_VALUE = re.compile(r"""(?<!\w)'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*" """, re.VERBOSE)
INTERRUPTIONS = re.compile(r"^Spot interruption on \d+ attempts;\s*")


class JournalPosition(TypedDict):
    device: int
    inode: int
    offset: int
    size: NotRequired[int]
    anchor: NotRequired[str]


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
    rows: NotRequired[dict[str, int]]
    legacy_through: NotRequired[float]
    unit: NotRequired[str]
    mark: NotRequired[Mark]
    pending_notice: NotRequired[str]


class WatchState(TypedDict):
    journal: JournalPosition
    causes: dict[str, OpenCause]
    cleared: NotRequired[dict[str, float]]


def state_directory() -> Path:
    return ssh_target_state_directory("aws")


def read_state(directory: Path) -> WatchState:
    try:
        encoded = (directory / PROBLEMS).read_bytes()
    except FileNotFoundError:
        return {"journal": {"device": 0, "inode": 0, "offset": 0, "size": 0, "anchor": EMPTY_ANCHOR}, "causes": {}}
    return cast(WatchState, snapshot_codec.parse_snapshot_value(cast(object, json.loads(encoded)), WatchState))


def save_state(directory: Path, state: WatchState) -> None:
    """Save the journal position and one line per cause in one replacement."""
    records = ",\n".join(f"    {json.dumps(key)}: {json.dumps(_redact(cause))}" for key, cause in state["causes"].items())
    content = ('{\n  "journal": ' + json.dumps(state["journal"]) + ',\n  "cleared": '
               + json.dumps(state.get("cleared", {})) + ',\n  "causes": {\n' + records + '\n  }\n}\n')
    write_locked_atomic(directory / PROBLEMS, content)


def _redact(value: object) -> object:
    if isinstance(value, dict):
        return {admin_secrets.redact(key): _redact(item) for key, item in cast(dict[str, object], value).items()}
    if isinstance(value, list):
        return [_redact(item) for item in cast(list[object], value)]
    if isinstance(value, str):
        return admin_secrets.redact(value)
    if isinstance(value, int) and 100_000_000_000 <= value <= 999_999_999_999:
        return admin_secrets.redact(str(value))
    return value


def _anchor(descriptor: int, end: int, anchor_bytes: int) -> str:
    size = min(anchor_bytes, end)
    return hashlib.sha256(os.pread(descriptor, size, end - size)).hexdigest()


@contextmanager
def _read_launches(path: Path, saved: JournalPosition,
                   anchor_bytes: int) -> Generator[tuple[JournalPosition, Iterator[dict[str, object]], bool]]:
    try:
        journal = path.open("rb")
    except FileNotFoundError:
        yield {**saved, "anchor": saved.get("anchor", EMPTY_ANCHOR)}, iter(()), False
        return
    with journal:
        descriptor = journal.fileno()
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        opened = os.fstat(descriptor)
        end = store.last_whole_row_end(journal)
        anchor = _anchor(descriptor, end, anchor_bytes)
        offset = saved["offset"]
        same_file = (saved["device"], saved["inode"]) == (opened.st_dev, opened.st_ino)
        start = 0
        if same_file and 0 < offset <= end and opened.st_size >= saved.get("size", offset):
            previous = anchor if offset == end else _anchor(descriptor, offset, anchor_bytes)
            if previous == saved.get("anchor"):
                start = offset
        current = JournalPosition(device=opened.st_dev, inode=opened.st_ino, offset=end,
                                  size=opened.st_size, anchor=anchor)
        yield current, store.whole_rows(journal, start), start == 0


def _text(fields: dict[str, object], key: str) -> str:
    value = fields.get(key)
    return display_field(value) if isinstance(value, str) else ""


def _record_cause(state: WatchState, row: dict[str, object], capacity_codes: frozenset[str],
                  notify: bool, replay: Counter[str] | None) -> None:
    from scripts.aws_target.cloud_gate import capacity_error, capacity_fallback

    result = _text(row, "result")
    if not result or result in ("launched", "finished", run_cost.EXPIRED_RESULT):
        return
    at = row.get("time")
    if not isinstance(at, (int, float)) or isinstance(at, bool) or not math.isfinite(at):
        return
    error_code, reason = _text(row, "error_code"), _text(row, "reason")
    detail = INTERRUPTIONS.sub("", reason)
    if (error_code in capacity_codes or detail in capacity_codes or capacity_fallback(detail)
            or capacity_error(f"({error_code})") or capacity_error(reason)):
        return
    reason = QUOTED_VALUE.sub("<word>", reason)
    key = hashlib.sha256(json.dumps((result, error_code, reason)).encode()).hexdigest()
    cleared_at = state.get("cleared", {}).get(key)
    if cleared_at is not None and at <= cleared_at:
        return
    fingerprint = hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
    causes = state["causes"]
    cause = causes.get(key)
    seen = 0
    if cause is not None:
        if "rows" not in cause:
            cause["legacy_through"] = cause["last_at"]
            cause["rows"] = {}
        seen = cause["rows"].get(fingerprint, 0)
    if replay is not None:
        replay[fingerprint] += 1
        if replay[fingerprint] <= seen or (cause is not None and at <= cause.get("legacy_through", -math.inf)):
            return
    recorded_job = row.get("gate_job")
    job = cast(dict[str, object], recorded_job) if isinstance(recorded_job, dict) else {}
    step = _text(job, "step") or _text(row, "step") or _text(row, "mode")
    if cause is not None:
        cause.setdefault("rows", {})[fingerprint] = seen + 1
        cause["count"] += 1
        cause["first_at"] = min(cause["first_at"], at)
        cause["last_at"] = max(cause["last_at"], at)
        if step and step not in cause["steps"]:
            cause["steps"].append(step)
        return
    cause = OpenCause(result=result, error_code=error_code, reason=reason, count=1, first_at=at, last_at=at,
                      steps=[step] if step else [], sample=row, rows={fingerprint: 1})
    if unit := _text(job, "unit") or _text(row, "unit"):
        cause["unit"] = unit
    if notify:
        cause["pending_notice"] = f"aws-launch-problem-{uuid4()}"
    causes[key] = cause


def _notice(key: str, cause: OpenCause) -> str:
    reason = " · ".join(admin_secrets.redact(part) for part in (cause["result"], cause["error_code"], cause["reason"]) if part)
    first = store.utc_iso(cause["first_at"])
    steps = ", ".join(admin_secrets.redact(step) for step in cause["steps"]) or "none recorded"
    unit = f"Unit: {admin_secrets.redact(cause['unit'])}\n" if "unit" in cause else ""
    return (f"AWS launch problem: {reason}\n"
            f"Cause key: {key}\nCount: {cause['count']}\nFirst: {first}\nSteps: {steps}\n{unit}")


def send_notice(receiver: str, text: str, key: str, *, timeout: float) -> bool:
    command = session_send_argv(receiver, sender="AWS launch watch", once_key=key)
    try:
        result = subprocess.run(command, input=text, text=True, capture_output=True,
                                timeout=timeout, check=False)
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


def _has_state(directory: Path) -> bool:
    return (directory / JOURNAL).is_file() or (directory / PROBLEMS).is_file()


def start(directory: Path) -> None:
    """Submit one watch to the user service manager."""
    if _has_state(directory):
        timeout = conf.read(CONFIG).value("submit_timeout_seconds", conf.positive_whole_seconds)
        python = Path(__file__).resolve().parents[1] / "lib/py"
        _ = subprocess.run(["systemd-run", "--user", "--collect", "--no-block", "--quiet", "--",
                            str(python), "-m", "scripts.aws_target.launch_watch", str(directory)],
                           check=True, timeout=timeout)


def watch_once(directory: Path, *, send: Callable[[str, str, str], bool] | None = None) -> None:
    """Record new rows, then send pending notices outside the state lock."""
    if not _has_state(directory):
        return
    settings = conf.read(CONFIG)
    with exclusive(directory / PROBLEMS_LOCK, wait=False) as lock:
        if lock is LockResult.BUSY:
            return
        state = read_state(directory)
        capacity_codes = settings.value("capacity_codes", lambda value: frozenset(code.strip() for code in value.split(",")))
        anchor_bytes = settings.value("anchor_bytes", conf.positive_whole)
        notify = switch.allowed(ALERT)
        with _read_launches(directory / JOURNAL, state["journal"], anchor_bytes) as (position, rows, rewind):
            replay = Counter[str]() if rewind else None
            for row in rows:
                _record_cause(state, row, capacity_codes, notify, replay)
        pending = [cause for cause in state["causes"].values() if "pending_notice" in cause]
        if not notify:
            for cause in pending:
                del cause["pending_notice"]
        if position != state["journal"] or (pending and not notify):
            state["journal"] = position
            save_state(directory, state)
    if notify and pending:
        _send_pending(directory, settings, send)


def _send_pending(directory: Path, settings: conf.ConfigRead, send: Callable[[str, str, str], bool] | None) -> None:
    with exclusive(directory / SEND_LOCK, wait=False) as lock:
        if lock is LockResult.BUSY:
            return
        with exclusive(directory / PROBLEMS_LOCK):
            pending = [(key, token) for key, cause in read_state(directory)["causes"].items()
                       if (token := cause.get("pending_notice"))]
        if not pending:
            return
        receiver = settings.text(RECEIVER)
        workers = settings.value("notice_workers", conf.positive_whole)
        if send is None:
            delivery = settings.value("delivery_timeout_seconds", conf.positive_whole_seconds)
            send = partial(send_notice, timeout=send_budget.seconds(delivery))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            attempts = {pool.submit(_send_if_pending, directory, send, receiver, key, token): (key, token)
                        for key, token in pending}
            for attempt in as_completed(attempts):
                if attempt.result():
                    _confirm_notice(directory, *attempts[attempt])


def _send_if_pending(directory: Path, send: Callable[[str, str, str], bool], receiver: str, key: str, token: str) -> bool:
    with exclusive(directory / PROBLEMS_LOCK):
        cause = read_state(directory)["causes"].get(key)
        if cause is None or cause.get("pending_notice") != token:
            return False
        text = _notice(key, cause)
    return send(receiver, text, token)


def _confirm_notice(directory: Path, key: str, token: str) -> None:
    with exclusive(directory / PROBLEMS_LOCK):
        state = read_state(directory)
        cause = state["causes"].get(key)
        if cause is not None and cause.get("pending_notice") == token:
            del cause["pending_notice"]
            save_state(directory, state)


if __name__ == "__main__":
    watch_once(Path(sys.argv[1]))

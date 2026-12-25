"""Record AWS launch causes and notify once per open cause."""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict, cast
from uuid import uuid4

from scripts.alerts import active, switch
from scripts.aws_target import admin_secrets, launch_evidence, ledger, run_cost
from scripts.aws_target.aws_cli import KEY_REFUSED_CODES
from scripts.build_queue import snapshot_codec
from scripts.build_targets.target_config import ssh_target_state_directory
from scripts.buildlog import store
from scripts.lib import conf
from scripts.lib.atomic_file import write_locked_atomic
from scripts.lib.display_text import display_field
from scripts.lib.file_lock import LockResult, exclusive
from scripts.message import send_budget, send_result
from scripts.message.session_send import session_send_argv

if TYPE_CHECKING:
    from scripts.production import duty_alert

ALERT = 70
CAPACITY_CODES = frozenset(("daily_limit", "Spot capacity unavailable"))
JOURNAL = "cloud-gate-launches.jsonl"
CPU_JOURNAL = ledger.CPU_JOURNAL
PROBLEMS = "aws-launch-causes.json"
# Branches without this code still write this file. Read it only when PROBLEMS does not exist.
OLD_PROBLEMS = "aws-launch-problems.json"
PROBLEMS_LOCK = "aws-launch-problems.lock"
SEND_LOCK = "aws-launch-notices.lock"
# The journal anchor uses a fixed hash window in the saved format.
ANCHOR_WINDOW_BYTES = 4096
EMPTY_ANCHOR = hashlib.sha256().hexdigest()
QUOTED_VALUE = re.compile(r"""(?<!\w)'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*" """, re.VERBOSE)
REFUSAL_ECHO = re.compile(r"[a-z0-9-]+\.[a-z0-9-]+ in [a-z0-9-]+:\s*[\w.-]*")
INTERRUPTIONS = re.compile(r"^(?:Spot interruption|AWS machine loss) on \d+ attempts?;\s*")


NO_LIVE_SPOT_OFFER = 'No gate variant has a live Spot offer within the cap and available capacity'
NO_REGIONAL_SPOT_CAPACITY = 'Spot capacity is unavailable in every configured region'
NO_CLOUD_CAPACITY_CHOICE = 'No cloud capacity choice remains'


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
    unit: NotRequired[str]
    mark: NotRequired[Mark]
    delivery: NotRequired[str]
    pending_notice: NotRequired[str]


class WatchState(TypedDict):
    journal: JournalPosition
    causes: dict[str, OpenCause]
    cleared: NotRequired[dict[str, float]]
    replay_after: NotRequired[float]
    cpu_journal: NotRequired[JournalPosition]


def state_directory() -> Path:
    return ssh_target_state_directory("aws")


def read_state(directory: Path) -> WatchState:
    """Read the state, or take it from the old file while no state file exists."""
    for name in (PROBLEMS, OLD_PROBLEMS):
        try:
            saved = cast(object, json.loads((directory / name).read_bytes()))
        except FileNotFoundError:
            continue
        state = cast(WatchState, snapshot_codec.parse_snapshot_value(saved, WatchState))
        # The parser drops unknown fields, so a later save would remove what newer code wrote.
        if name == PROBLEMS and state != saved:
            raise ValueError(f"{name} has fields that this code does not know")
        return state
    return {"journal": {"device": 0, "inode": 0, "offset": 0, "size": 0, "anchor": EMPTY_ANCHOR}, "causes": {}}


def save_state(directory: Path, state: WatchState) -> None:
    """Save the journal position and one line per cause in one replacement."""
    records = ",\n".join(f"    {json.dumps(key)}: {json.dumps(_redact(cause))}" for key, cause in state["causes"].items())
    fields = ',\n'.join(f'  {json.dumps(key)}: {json.dumps(value)}' for key, value in state.items() if key != 'causes')
    content = '{\n' + fields + ',\n  "causes": {\n' + records + '\n  }\n}\n'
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


def _anchor(descriptor: int, end: int) -> str:
    """Hash a fixed sample before the journal position."""
    size = min(ANCHOR_WINDOW_BYTES, end)
    return hashlib.sha256(os.pread(descriptor, size, end - size)).hexdigest()


@contextmanager
def _read_launches(path: Path, saved: JournalPosition) -> Generator[
        tuple[JournalPosition, Iterator[dict[str, object]], bool]]:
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
        anchor = _anchor(descriptor, end)
        offset = saved["offset"]
        same_file = (saved["device"], saved["inode"]) == (opened.st_dev, opened.st_ino)
        resume = False
        if same_file and 0 <= offset <= end and opened.st_size >= saved.get("size", offset):
            previous = anchor if offset == end else _anchor(descriptor, offset)
            resume = previous == saved.get("anchor")
        current = JournalPosition(device=opened.st_dev, inode=opened.st_ino, offset=end,
                                  size=opened.st_size, anchor=anchor)
        yield current, store.whole_rows(journal, offset if resume else 0), not resume


def _text(fields: dict[str, object], key: str) -> str:
    value = fields.get(key)
    return display_field(value) if isinstance(value, str) else ""


AWS_LAUNCH_ERROR = re.compile(
    r'\bAn error occurred \(([A-Za-z0-9_.-]+)\) when calling the ([A-Z][A-Za-z0-9]*) operation\b')
_LAUNCH_CODE_WORDS = KEY_REFUSED_CODES | ledger.GATE_ZONE_REFUSALS | run_cost.QUOTA_REFUSALS | ledger.SPOT_INTERRUPTION_CODES | {
    'AccessDenied', 'AccessDeniedException', 'Blocked', 'Client.UnauthorizedOperation', 'DryRunOperation',
    'EndpointConnectionError', 'Forbidden',
    'IdempotentParameterMismatch', 'InsufficientFreeAddressesInSubnet', 'InternalError', 'InternalFailure',
    'InvalidAMIID.NotFound', 'InvalidInstanceID.NotFound', 'InvalidInstanceType', 'InvalidInstanceType.NotFound',
    'InvalidParameter', 'InvalidParameterCombination', 'InvalidParameterValue', 'OptInRequired',
    'RequestLimitExceeded', 'RequestTimeout', 'ServerInternal', 'ServiceUnavailable', 'Throttling',
    'ThrottlingException', 'UnauthorizedOperation', 'Unavailable', 'Unsupported', 'UnsupportedOperation',
    'ValidationError', 'ValidationException',
}
_BRACKETED_LAUNCH_CODE = re.compile(r'[A-Z][a-z0-9]*(?:[A-Z.][A-Za-z0-9]+)+|[1-5][0-9]{2}')


def launch_error_code(reason: str) -> str:
    header = AWS_LAUNCH_ERROR.search(reason)
    matches = (header,) if header else re.finditer(r'\(([A-Za-z0-9_.-]+)\)', reason)
    for match in matches:
        code = match[1]
        if code in _LAUNCH_CODE_WORDS or _BRACKETED_LAUNCH_CODE.fullmatch(code):
            return code
    code = reason.partition(':')[0].strip()
    return code if code in _LAUNCH_CODE_WORDS else ''


def capacity_error(reason: str) -> bool:
    return any(code in reason for code in ('InsufficientInstanceCapacity', 'InsufficientSpotCapacity',
                                           'MaxSpotInstanceCountExceeded', 'VcpuLimitExceeded', 'SpotMaxPriceTooLow',
                                           '(Unsupported)', '(InvalidInstanceType)', '(InvalidInstanceType.NotFound)'))


def capacity_fallback(reason: str) -> bool:
    return reason in (NO_LIVE_SPOT_OFFER, NO_REGIONAL_SPOT_CAPACITY, NO_CLOUD_CAPACITY_CHOICE)


def _cause_fields(row: dict[str, object]) -> tuple[str, str, str]:
    reason = _text(row, "reason").removeprefix("TimeoutExpired: ")
    if error := AWS_LAUNCH_ERROR.search(reason):
        code, reason = admin_secrets.redact(error[1]), error[2]
    else:
        raw_code = _text(row, "error_code")
        code = launch_error_code(reason) or (admin_secrets.redact(raw_code) if not reason or raw_code in _LAUNCH_CODE_WORDS else "")
        reason = QUOTED_VALUE.sub("<word>", admin_secrets.redact(reason))
    stable = re.sub(r"\b[0-9]+\b", "<count>", INTERRUPTIONS.sub("", reason))
    return hashlib.sha256(json.dumps((code, stable)).encode()).hexdigest(), code, reason


def _upgrade(state: WatchState) -> None:
    old = state["causes"].values()
    state["causes"] = {}
    state["replay_after"] = time.time()
    for cause in old:
        key, code, reason = _cause_fields(cause["sample"])
        if key in state["causes"]:
            first = state["causes"][key]
            first["count"] += cause["count"]
            first["first_at"] = min(first["first_at"], cause["first_at"])
            first["last_at"] = max(first["last_at"], cause["last_at"])
            first["steps"] = list(dict.fromkeys(first["steps"] + cause["steps"]))
            if "mark" in cause:
                _ = first.setdefault("mark", cause["mark"])
        else:
            _ = cause.pop("pending_notice", None)
            cause.update(error_code=code, reason=reason, delivery="", rows={})
            state["causes"][key] = cause


def _record_cause(state: WatchState, row: dict[str, object], replay: Counter[str] | None, notify: bool) -> None:
    result = _text(row, "result")
    if result not in ("refused", "fallback"):
        return
    at = row.get("time")
    if not isinstance(at, (int, float)) or isinstance(at, bool) or not math.isfinite(at):
        return
    if replay is not None and at <= state.get("replay_after", -math.inf):
        return
    raw_code, detail = _text(row, "error_code"), INTERRUPTIONS.sub("", _text(row, "reason"))
    if result == "fallback" and (REFUSAL_ECHO.fullmatch(detail) or capacity_error(detail)
                                 or (row.get("mode") == "gpu-size-trial" and not raw_code and not detail)):
        return
    if (raw_code in CAPACITY_CODES or detail in CAPACITY_CODES or capacity_fallback(detail)
            or "cloud gates are off" in detail.lower()
            or raw_code in launch_evidence.NormalLaunchRefusal):
        return
    key, error_code, reason = _cause_fields(row)
    if error_code in launch_evidence.NormalLaunchRefusal:
        return
    cleared_at = state.get("cleared", {}).get(key)
    if cleared_at is not None and at <= cleared_at:
        return
    fingerprint = hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
    causes = state["causes"]
    cause = causes.get(key)
    if replay is not None:
        replay[fingerprint] += 1
    recorded_job = row.get("gate_job")
    job = cast(dict[str, object], recorded_job) if isinstance(recorded_job, dict) else {}
    step = _text(job, "step") or _text(row, "step") or _text(row, "mode")
    if cause is not None:
        assert "rows" in cause
        seen = cause["rows"].get(fingerprint, 0)
        if replay is not None and replay[fingerprint] <= seen:
            return
        cause["rows"][fingerprint] = seen + 1
        cause["count"] += 1
        cause["first_at"] = min(cause["first_at"], at)
        cause["last_at"] = max(cause["last_at"], at)
        if step and step not in cause["steps"]:
            cause["steps"].append(step)
    else:
        cause = OpenCause(result=result, error_code=error_code, reason=reason, count=1, first_at=at, last_at=at,
                          steps=[step] if step else [], sample=row, rows={fingerprint: 1}, delivery="")
        if unit := _text(job, "unit") or _text(row, "unit"):
            cause["unit"] = unit
        causes[key] = cause
    if notify and not cause.get("delivery"):
        cause["delivery"] = "Pending"
        cause["pending_notice"] = f"aws-launch-problem-{uuid4()}"


def _description(cause: OpenCause) -> str:
    reason = cause["reason"].rstrip(".")
    code = cause["error_code"]
    return f"{reason} ({code})" if code and reason else code or reason or "unknown code"


def _notice(key: str, cause: OpenCause) -> str:
    command = f"~/.claude/scripts/lib/py -m scripts.aws_target.launch_problems clear {key[:8]}"
    return f"AWS did not start a test run. Cause: {_description(cause)}. After the fix, run: {command}."


def record_active(state: WatchState) -> None:
    """Make the shown alert agree with the state, also after a branch with old code changed it."""
    causes = [(key, cause, delivery) for key, cause in state["causes"].items()
              if (delivery := cause.get("delivery"))]
    try:
        if not causes:
            active.clear(ALERT)
        else:
            lines: list[str] = []
            for key, cause, delivery in causes:
                last = active.time_mark(cause["last_at"])
                lines.append(f'{_description(cause)} · {cause["count"]} · {last} · {delivery} · {key[:8]}')
            alert = active.ActiveAlert(happened="AWS did not start a test run.",
                since=min(cause["first_at"] for _, cause, _ in causes), action="Clear each cause after the fix.",
                notice="\n".join(lines), sent_to="\n".join(dict.fromkeys(status for _, _, status in causes)),
                clears="The receiver clears the line")
            if active.current(ALERT, time.time()) != alert:
                active.record(ALERT, alert)
    except OSError as error:
        print(f'AWS launch watch: cannot update the alert ({type(error).__name__})', file=sys.stderr)


LaunchNoticeResult = Literal['sent', 'skipped', 'queued', 'kept', True, False]


def send_notice(receiver: str, text: str, key: str, *, timeout: float) -> LaunchNoticeResult:
    command = session_send_argv(receiver, sender='AWS launch watch', once_key=key, urgent=False)
    try:
        result = subprocess.run(command, input=text, text=True, capture_output=True,
                                timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"AWS launch watch: message to {receiver} failed: {error}", file=sys.stderr)
        return False
    outcome = send_result.send_outcome(result.returncode, result.stdout)
    if isinstance(outcome, send_result.ConfirmedSendOutcome):
        status = outcome.header.outcome
        if status in ('sent', 'skipped', 'queued', 'kept'):
            return status
    print(f"AWS launch watch: message to {receiver} unconfirmed: {result.stdout.strip() or result.returncode}",
          file=sys.stderr)
    return False


def _has_state(directory: Path) -> bool:
    return any((directory / name).is_file() for name in (JOURNAL, CPU_JOURNAL, PROBLEMS, OLD_PROBLEMS))


def start(directory: Path) -> None:
    """Submit one watch to the user service manager."""
    if _has_state(directory):
        python = Path(__file__).resolve().parents[1] / "lib/py"
        _ = subprocess.run(["systemd-run", "--user", "--collect", "--no-block", "--quiet", "--",
                            str(python), "-m", "scripts.aws_target.launch_watch", str(directory)],
                           check=True)


def watch_once(directory: Path, *, send: Callable[[str, str, str], bool] | None = None) -> None:
    """Record new rows, then send pending notices outside the state lock."""
    if not _has_state(directory):
        return
    with exclusive(directory / PROBLEMS_LOCK, wait=False) as lock:
        if lock is LockResult.BUSY:
            return
        unsaved = not (directory / PROBLEMS).exists()
        first_run = unsaved and not (directory / OLD_PROBLEMS).exists()
        try:
            state = read_state(directory)
        except ValueError as error:
            print(f"AWS launch watch: cannot read the state: {error}", file=sys.stderr)
            return
        old_form = "replay_after" not in state or any("delivery" not in cause for cause in state["causes"].values())
        if old_form:
            _upgrade(state)
        changed = unsaved or old_form
        notify = switch.allowed(ALERT)
        journals: tuple[tuple[str, Literal['journal', 'cpu_journal']], ...] = (
            (JOURNAL, 'journal'), (CPU_JOURNAL, 'cpu_journal'))
        for journal, field in journals:
            previous = state.get(field, JournalPosition(device=0, inode=0, offset=0))
            with _read_launches(directory / journal, previous) as (position, rows, rewind):
                if not first_run:
                    replay = Counter[str]() if rewind else None
                    for row in rows:
                        _record_cause(state, row, replay, notify)
                changed |= position != previous
                state[field] = position
        pending = [cause for cause in state["causes"].values() if "pending_notice" in cause]
        if not notify:
            for cause in pending:
                del cause["pending_notice"]
                cause["delivery"] = ""
            changed |= bool(pending)
        if changed:
            save_state(directory, state)
        record_active(state)
    if notify and pending:
        _send_pending(directory, send)


def _send_pending(directory: Path, send: Callable[[str, str, str], bool] | None) -> None:
    with exclusive(directory / SEND_LOCK, wait=False) as lock:
        if lock is LockResult.BUSY:
            return
        with exclusive(directory / PROBLEMS_LOCK):
            pending = [(key, token) for key, cause in read_state(directory)['causes'].items()
                       if (token := cause.get('pending_notice'))]
        if not pending:
            return
        # Each AWS run imports this module and waits with it. Only a notice needs the staff code.
        from scripts.production import duty_alert

        try:
            configuration = conf.read('aws_target')
            recipient = duty_alert.configured(configuration, 'notification_recipient')
            sender = send if send is not None else partial(send_notice, timeout=send_budget.seconds())
        except conf.Unusable as error:
            detail = " ".join(str(error).splitlines())
            print(f"AWS launch watch: notice remains pending: {detail}", file=sys.stderr)
            return
        for key, token in pending:
            receipt = _send_if_pending(directory, sender, recipient, key, token)
            if receipt:
                status = 'Sent' if receipt is True else receipt.capitalize()
                _confirm_notice(directory, key, token, f'{status} to {recipient.address}')


def _send_if_pending(directory: Path, send: Callable[[str, str, str], LaunchNoticeResult], recipient: duty_alert.Recipient,
                     key: str, token: str) -> LaunchNoticeResult:
    with exclusive(directory / PROBLEMS_LOCK):
        cause = read_state(directory)['causes'].get(key)
        if cause is None or cause.get('pending_notice') != token or not switch.allowed(ALERT):
            return False
        text = _notice(key, cause)
    return send(recipient.address, recipient.message(text), token)


def _confirm_notice(directory: Path, key: str, token: str, delivery: str) -> None:
    with exclusive(directory / PROBLEMS_LOCK):
        state = read_state(directory)
        cause = state['causes'].get(key)
        if cause is not None and cause.get('pending_notice') == token:
            del cause['pending_notice']
            cause['delivery'] = delivery
            save_state(directory, state)
            record_active(state)


if __name__ == "__main__":
    watch_once(Path(sys.argv[1]))

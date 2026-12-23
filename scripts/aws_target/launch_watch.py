"""Record AWS launch causes and notify once per region and type streak."""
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
from typing import Literal, NotRequired, TypedDict, cast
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
from scripts.production import duty_alert

ALERT = 70
CAPACITY_CODES = frozenset(("daily_limit", "Spot capacity unavailable"))
JOURNAL = "cloud-gate-launches.jsonl"
CPU_JOURNAL = ledger.CPU_JOURNAL
PROBLEMS = "aws-launch-problems.json"
PROBLEMS_LOCK = "aws-launch-problems.lock"
SEND_LOCK = "aws-launch-notices.lock"
# The journal anchor uses a fixed hash window in the saved format.
ANCHOR_WINDOW_BYTES = 4096
EMPTY_ANCHOR = hashlib.sha256().hexdigest()
QUOTED_VALUE = re.compile(r"""(?<!\w)'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*" """, re.VERBOSE)
INTERRUPTIONS = re.compile(r"^Spot interruption on \d+ attempts;\s*")


NO_LIVE_SPOT_OFFER = 'No gate variant has a live Spot offer within the cap and available capacity'
NO_REGIONAL_SPOT_CAPACITY = 'Spot capacity is unavailable in every configured region'
NO_CLOUD_CAPACITY_CHOICE = 'No cloud capacity choice remains'


class JournalPosition(TypedDict):
    device: int
    inode: int
    offset: int
    size: NotRequired[int]
    anchor: NotRequired[str]
    alert_through: NotRequired[float]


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


class LaunchStreak(TypedDict):
    region: str
    instance_type: str
    error_code: str
    since: float
    delivery: str
    pending_notice: NotRequired[str]


class WatchState(TypedDict):
    journal: JournalPosition
    causes: dict[str, OpenCause]
    cleared: NotRequired[dict[str, float]]
    replay_after: NotRequired[float]
    cpu_journal: NotRequired[JournalPosition]
    streaks: NotRequired[dict[str, LaunchStreak]]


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
    'AccessDenied', 'AccessDeniedException', 'Client.UnauthorizedOperation', 'DryRunOperation', 'EndpointConnectionError', 'Forbidden',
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


def _record_cause(state: WatchState, row: dict[str, object], replay: Counter[str] | None) -> None:
    result = _text(row, "result")
    if not result or result in ("launched", "finished", run_cost.EXPIRED_RESULT):
        return
    at = row.get("time")
    if not isinstance(at, (int, float)) or isinstance(at, bool) or not math.isfinite(at):
        return
    if replay is not None and at <= state.get("replay_after", -math.inf):
        return
    error_code, reason = _text(row, "error_code"), _text(row, "reason")
    if result == "fallback" and row.get("mode") == "gpu-size-trial" and not error_code and not reason:
        return
    detail = INTERRUPTIONS.sub("", reason)
    if (error_code in CAPACITY_CODES or detail in CAPACITY_CODES or capacity_fallback(detail)
            or capacity_error(f"({error_code})") or capacity_error(reason)):
        return
    error_code = launch_error_code(reason) or launch_error_code(error_code)
    aws_error = AWS_LAUNCH_ERROR.search(reason)
    if aws_error and error_code == aws_error[1]:
        reason = aws_error[2]
    else:
        reason = QUOTED_VALUE.sub("<word>", admin_secrets.redact(reason))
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
    causes[key] = cause


def _record_streak(streaks: dict[str, LaunchStreak], row: dict[str, object], at: float, notify: bool) -> None:
    region, size = _text(row, 'region'), _text(row, 'instance_type')
    if not re.fullmatch(r'[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+', region) or not re.fullmatch(r'[a-z0-9-]+\.[a-z0-9-]+', size):
        return
    key = f'{region}/{size}'
    if row.get('result') == 'launched' and row.get('launch_confirmed') is True:
        _ = streaks.pop(key, None)
    elif row.get('result') == 'refused':
        refusal = launch_evidence.classify_launch_row(row, frozenset())
        if not isinstance(refusal, launch_evidence.OtherLaunchRefusal):
            return
        if key in streaks:
            streaks[key]['error_code'] = refusal.value
            return
        streak = LaunchStreak(region=region, instance_type=size, error_code=refusal.value,
                              since=at, delivery='Pending' if notify else 'Off')
        if notify:
            streak['pending_notice'] = f'aws-launch-problem-{uuid4()}'
        streaks[key] = streak


def _notice(streak: LaunchStreak) -> str:
    return (f'AWS failed to launch {streak["instance_type"]} in {streak["region"]} '
            f'({streak["error_code"]}). Check the launch log.')


def _record_active(state: WatchState) -> None:
    streaks = state.get('streaks', {})
    try:
        if not streaks:
            active.clear(ALERT)
        else:
            active.record(ALERT, active.ActiveAlert(happened='AWS launch requests failed.',
                since=min(streak['since'] for streak in streaks.values()), action='Check the launch log.',
                notice='\n'.join(_notice(streak) for streak in streaks.values()),
                sent_to='\n'.join(f'{key}: {streak["delivery"]}' for key, streak in streaks.items()),
                clears='A confirmed launch clears its region and instance type.'))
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
    return any((directory / name).is_file() for name in (JOURNAL, CPU_JOURNAL, PROBLEMS))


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
        first_run = not (directory / PROBLEMS).exists()
        state = read_state(directory)
        upgrade = "replay_after" not in state
        streak_upgrade = 'streaks' not in state
        if upgrade or streak_upgrade:
            for cause in state["causes"].values():
                _ = cause.pop("pending_notice", None)
        if upgrade:
            state["replay_after"] = time.time()
        notify = switch.allowed(ALERT)
        streaks = state.setdefault('streaks', {})
        changed = upgrade or streak_upgrade
        events: list[tuple[float, dict[str, object]]] = []
        journals: tuple[tuple[str, Literal['journal', 'cpu_journal']], ...] = (
            (JOURNAL, 'journal'), (CPU_JOURNAL, 'cpu_journal'))
        for journal, field in journals:
            previous = state.get(field, JournalPosition(device=0, inode=0, offset=0))
            with _read_launches(directory / journal, previous) as (position, rows, rewind):
                through = previous.get('alert_through', -math.inf)
                last = through
                replay = Counter[str]() if rewind else None
                for row in rows:
                    if field == 'journal' and not first_run:
                        _record_cause(state, row, replay)
                    at = row.get('time')
                    if not isinstance(at, (int, float)) or isinstance(at, bool) or not math.isfinite(at):
                        continue
                    last = max(last, at)
                    if not first_run and (not rewind or not streak_upgrade and at > through):
                        events.append((at, row))
                if math.isfinite(last):
                    position['alert_through'] = last
                changed |= position != previous
                state[field] = position
        for at, row in sorted(events, key=lambda event: event[0]):
            _record_streak(streaks, row, at, notify)
        pending = [streak for streak in streaks.values() if 'pending_notice' in streak]
        if not notify:
            for streak in pending:
                del streak['pending_notice']
                streak['delivery'] = 'Off'
            changed |= bool(pending)
        if changed:
            save_state(directory, state)
            _record_active(state)
    if notify and pending:
        _send_pending(directory, send)


def _send_pending(directory: Path, send: Callable[[str, str, str], bool] | None) -> None:
    with exclusive(directory / SEND_LOCK, wait=False) as lock:
        if lock is LockResult.BUSY:
            return
        with exclusive(directory / PROBLEMS_LOCK):
            pending = [(key, token) for key, streak in read_state(directory).get('streaks', {}).items()
                       if (token := streak.get('pending_notice'))]
        if not pending:
            return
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
        streak = read_state(directory).get('streaks', {}).get(key)
        if streak is None or streak.get('pending_notice') != token or not switch.allowed(ALERT):
            return False
        text = _notice(streak)
    return send(recipient.address, recipient.message(text), token)


def _confirm_notice(directory: Path, key: str, token: str, delivery: str) -> None:
    with exclusive(directory / PROBLEMS_LOCK):
        state = read_state(directory)
        streak = state.get('streaks', {}).get(key)
        if streak is not None and streak.get('pending_notice') == token:
            del streak['pending_notice']
            streak['delivery'] = delivery
            save_state(directory, state)
            _record_active(state)


if __name__ == "__main__":
    watch_once(Path(sys.argv[1]))

"""Send grouped AWS page read notices to the configured duty holder."""
from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import time
from typing import Literal, NotRequired, TypedDict, cast
from uuid import uuid4

from scripts.alerts import active, switch
from scripts.build_queue import snapshot_codec
from scripts.lib import conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.file_lock import LockResult, exclusive
from scripts.message import send_budget, send_result
from scripts.message.session_send import refuses_on_record_copy, send_argv
from scripts.production import duty_alert

AWS_PAGE_READ_ALERT = 69
STATE_NAME = 'aws-page-read-outages.json'
READ_ACTION = 'Check the AWS page reads.'
NoticeResult = Literal['sent', 'kept', 'skipped', 'queued', 'off', False]
NoticeSender = Callable[[str, str, conf.ConfigRead], NoticeResult]


class OutageState(TypedDict):
    outages: dict[str, str]
    notices: dict[str, str]
    private_outages: NotRequired[dict[str, str]]
    private_notices: NotRequired[list[str]]
    failures: NotRequired[dict[str, str]]
    since: NotRequired[float]
    delivery: NotRequired[str]


def send_notice(key: str, message: str, settings: conf.ConfigRead) -> NoticeResult:
    if refuses_on_record_copy():
        # The notice stays pending, so the live console or the hourly publisher sends it.
        return False
    if not switch.allowed(AWS_PAGE_READ_ALERT):
        return 'off'
    try:
        recipient = duty_alert.configured(settings, 'notification_recipient')
        timeout = settings.whole('notification_timeout_s')
        command = send_argv('--to', recipient.address, '--from', 'AWS page', '--key', key, '--once-per-key',
                            '--timeout', f'{timeout:g}', '--text', recipient.message(message), urgent=False)
        result = subprocess.run(command, capture_output=True, text=True, check=False,
                                timeout=send_budget.seconds(timeout))
    except conf.Unusable as error:
        print(f'aws_page: cannot send AWS read notices: {error}', file=sys.stderr)
        return False
    except (OSError, subprocess.SubprocessError):
        return False
    outcome = send_result.send_outcome(result.returncode, result.stdout)
    if isinstance(outcome, send_result.ConfirmedSendOutcome):
        status = outcome.header.outcome
        if status in ('sent', 'kept', 'skipped', 'queued'):
            return status
    return False


def _read_state(path: Path) -> OutageState:
    try:
        raw = cast(object, json.loads(path.read_text(encoding='utf-8')))
    except FileNotFoundError:
        return {'outages': {}, 'notices': {}}
    return cast(OutageState, snapshot_codec.parse_snapshot_value(raw, OutageState))


def _record_active(state: OutageState) -> None:
    if not state['outages']:
        active.clear(AWS_PAGE_READ_ALERT)
        return
    failures = state.get('failures', {})
    text = '\n'.join(f'{name} failed: {failures[name]}.' if name in failures else f'{name} failed.'
                     for name in state['outages'])
    active.record(AWS_PAGE_READ_ALERT, active.ActiveAlert(
        happened='AWS page reads failed.', since=state.get('since', time.time()), action=READ_ACTION,
        notice=text, sent_to='Pending' if state['notices'] else state.get('delivery', ''),
        clears='The next good read clears each failure.'))


def record(directory: Path, reads: Mapping[str, str | None], *, private: bool = False) -> None:
    """Save one group per transition type. A missing reading leaves its outage open."""
    if not reads:
        return
    path = directory / STATE_NAME
    try:
        with exclusive(path.with_suffix('.lock')):
            state = _read_state(path)
            outages = state.setdefault('private_outages', {}) if private else state['outages']
            had_outages = bool(outages)
            failures: dict[str, str] = {}
            recoveries: dict[str, str] = {}
            for name, failure in reads.items():
                key = outages.get(name)
                if key is None and failure is not None:
                    outages[name] = key = f'aws-page-read:{uuid4()}'
                    failures[key] = f'{name} failed: {failure}.'
                elif key is not None and failure is None:
                    del outages[name]
                    recoveries[f'{key}:clear'] = f'{name} works again.'
            notices: dict[str, str] = {}
            for group, status in ((failures, 'failed'), (recoveries, 'work again')):
                if group:
                    lines = list(group.values())
                    if len(lines) > 1:
                        lines.insert(0, f'{len(lines)} AWS page reads {status}.')
                    notices[next(iter(group))] = '\n'.join(lines)
            if private:
                if notices:
                    state['private_notices'] = list(notices.values())
            else:
                state['notices'].update(notices)
                details = state.setdefault('failures', {})
                for name, failure in reads.items():
                    if failure is None:
                        _ = details.pop(name, None)
                    else:
                        details[name] = failure
                if outages and not had_outages:
                    state['since'] = time.time()
            if notices or not private:
                write_text_atomic(path, json.dumps(state) + '\n', new_file_mode=0o600)
            if not private and directory.resolve() == _live_state_directory().resolve():
                _record_active(state)
    except (OSError, ValueError) as error:
        print(f'aws_page: cannot record AWS read notices ({type(error).__name__})', file=sys.stderr)


def _live_state_directory() -> Path:
    # Use the default AWS target path under the account home from pwd.
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / '.local/state/build-targets/aws'


def deliver(directory: Path, settings: conf.ConfigRead, *, notice_sender: NoticeSender | None = None) -> None:
    """Send saved notices in order. Let publishers record new notices during delivery."""
    path = directory / STATE_NAME
    if notice_sender is None or not path.exists():
        return
    try:
        if directory.resolve() != _live_state_directory().resolve():
            print('aws_page: skip AWS read notices for a non-live state folder', file=sys.stderr)
            return
        with exclusive(path.with_suffix('.send.lock'), wait=False) as access:
            if access is LockResult.BUSY:
                return
            sent: list[str] = []
            delivery = ''
            with exclusive(path.with_suffix('.lock')):
                pending = tuple(_read_state(path)['notices'])
            for key in pending:
                with exclusive(path.with_suffix('.lock')):
                    message = _read_state(path)['notices'].get(key)
                if message is None:
                    continue
                result = notice_sender(key, message, settings)
                if result is False:
                    print('aws_page: AWS read notice remains pending', file=sys.stderr)
                    break
                sent.append(key)
                delivery = result.capitalize()
            if not sent:
                return
            with exclusive(path.with_suffix('.lock')):
                state = _read_state(path)
                for key in sent:
                    del state['notices'][key]
                state['delivery'] = delivery
                write_text_atomic(path, json.dumps(state) + '\n', new_file_mode=0o600)
                _record_active(state)
    except (OSError, ValueError) as error:
        print(f'aws_page: cannot deliver AWS read notices ({type(error).__name__})', file=sys.stderr)

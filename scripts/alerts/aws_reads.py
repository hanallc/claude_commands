"""Send grouped AWS page read notices to the configured duty holder."""
from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
from typing import TypedDict, cast
from uuid import uuid4

from scripts.alerts import switch
from scripts.lib import conf
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.file_lock import LockResult, exclusive
from scripts.message import send_budget, send_result
from scripts.message.session_send import send_argv
from scripts.production import duty_alert

AWS_PAGE_READ_ALERT = 69
STATE_NAME = 'aws-page-read-outages.json'


class OutageState(TypedDict):
    outages: dict[str, str]
    notices: dict[str, str]


def send_notice(key: str, message: str, settings: conf.ConfigRead) -> bool:
    if not switch.allowed(AWS_PAGE_READ_ALERT):
        return True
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
    return (isinstance(outcome, send_result.ConfirmedSendOutcome)
            and outcome.header.outcome in ('sent', 'kept', 'skipped', 'queued'))


def _read_state(path: Path) -> OutageState:
    try:
        raw = cast(object, json.loads(path.read_text(encoding='utf-8')))
    except FileNotFoundError:
        return {'outages': {}, 'notices': {}}
    if not isinstance(raw, dict):
        raise ValueError('Invalid AWS read outage state')
    record = cast(dict[str, object], raw)
    fields: list[dict[str, str]] = []
    for name in ('outages', 'notices'):
        value = record.get(name)
        if not isinstance(value, dict) or not all(isinstance(key, str) and isinstance(text, str)
                                                  for key, text in cast(dict[object, object], value).items()):
            raise ValueError('Invalid AWS read outage state')
        fields.append(cast(dict[str, str], value))
    return {'outages': fields[0], 'notices': fields[1]}


def record(directory: Path, reads: Mapping[str, str | None]) -> None:
    """Save one group per transition type. A missing reading leaves its outage open."""
    if not reads:
        return
    path = directory / STATE_NAME
    try:
        with exclusive(path.with_suffix('.lock')):
            state = _read_state(path)
            outages, notices = state['outages'], state['notices']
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
            for group, status in ((failures, 'failed'), (recoveries, 'work again')):
                if group:
                    lines = list(group.values())
                    if len(lines) > 1:
                        lines.insert(0, f'{len(lines)} AWS page reads {status}.')
                    notices[next(iter(group))] = '\n'.join(lines)
            if failures or recoveries:
                write_text_atomic(path, json.dumps(state) + '\n', new_file_mode=0o600)
    except (OSError, ValueError) as error:
        print(f'aws_page: cannot record AWS read notices ({type(error).__name__})', file=sys.stderr)


def _live_state_directory() -> Path:
    # Use the default AWS target path under the account home from pwd.
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / '.local/state/build-targets/aws'


def deliver(directory: Path, settings: conf.ConfigRead) -> None:
    """Send saved notices in order. Let publishers record new notices during delivery."""
    path = directory / STATE_NAME
    if not path.exists():
        return
    try:
        if directory.resolve() != _live_state_directory().resolve():
            print('aws_page: skip AWS read notices for a non-live state folder', file=sys.stderr)
            return
        with exclusive(path.with_suffix('.send.lock'), wait=False) as access:
            if access is LockResult.BUSY:
                return
            notices = _read_state(path)['notices']
            sent: list[str] = []
            for key, message in notices.items():
                if not send_notice(key, message, settings):
                    print(f'aws_page: AWS read notice remains pending: {message}', file=sys.stderr)
                    break
                sent.append(key)
            if not sent:
                return
            with exclusive(path.with_suffix('.lock')):
                state = _read_state(path)
                for key in sent:
                    del state['notices'][key]
                write_text_atomic(path, json.dumps(state) + '\n', new_file_mode=0o600)
    except (OSError, ValueError) as error:
        print(f'aws_page: cannot deliver AWS read notices ({type(error).__name__})', file=sys.stderr)

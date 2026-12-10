"""Send Bob one failure and one recovery notice for each AWS page read outage."""
from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import subprocess
import sys
from typing import TypedDict, cast
from uuid import uuid4

from scripts.alerts import switch
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.file_lock import exclusive
from scripts.message import send_budget, send_result
from scripts.message.session_send import send_argv

AWS_PAGE_READ_ALERT = 69


class OutageState(TypedDict):
    outages: dict[str, str]
    notices: dict[str, str]


def send_notice(key: str, message: str, timeout: float) -> bool:
    if not switch.allowed(AWS_PAGE_READ_ALERT):
        return True
    command = send_argv('--to', 'bob', '--from', 'AWS page', '--key', key, '--once-per-key',
                        '--timeout', f'{timeout:g}', '--text', message, urgent=False)
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False,
                                timeout=send_budget.seconds(timeout))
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


def update(directory: Path, reads: Mapping[str, str | None], timeout: float) -> None:
    """Save transitions before sending. A missing reading leaves its outage open."""
    path = directory / 'aws-page-read-outages.json'
    if not reads and not path.exists():
        return
    try:
        with exclusive(path.with_suffix('.lock')):
            state = _read_state(path)
            outages, notices = state['outages'], state['notices']
            changed = False
            for name, failure in reads.items():
                key = outages.get(name)
                if key is None and failure is not None:
                    outages[name] = key = f'aws-page-read:{uuid4()}'
                    notices[key] = f'{name} failed: {failure}.'
                    changed = True
                elif key is not None and failure is None:
                    del outages[name]
                    notices[f'{key}:clear'] = f'{name} works again.'
                    changed = True
            if changed:
                write_text_atomic(path, json.dumps(state) + '\n', new_file_mode=0o600)
            for key, message in tuple(notices.items()):
                if not send_notice(key, message, timeout):
                    print(f'aws_page: AWS read notice remains pending: {message}', file=sys.stderr)
                    break
                del notices[key]
                write_text_atomic(path, json.dumps(state) + '\n', new_file_mode=0o600)
    except (OSError, ValueError) as error:
        print(f'aws_page: cannot update AWS read notices ({type(error).__name__})', file=sys.stderr)

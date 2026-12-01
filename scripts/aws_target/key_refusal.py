"""Stop the AWS calls of the controller after AWS refuses its key.

A refused key refuses every later call too, so each tick would only repeat the refusal.
The record holds the calls until a tick sees every AWS machine off and a later tick sees one on.
The hourly job and the cloud gate route read the record too, so they also make no call while it exists.
The tick that writes the record sends one message for it; later ticks make no call and send nothing.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import json
from pathlib import Path
import subprocess
from typing import cast

from scripts.aws_target import ledger
from scripts.lib import user_zone
from scripts.lib.atomic_file import write_text_atomic
from scripts.message import session_send

RECORD_NAME = 'key_refused.json'
UNREADABLE_CODE = 'unreadable refusal record'
REFUSED_REASON = 'AWS refused the key; no AWS call until a person turns every AWS machine off and then one on'


@dataclass(frozen=True)
class KeyRefused:
    """AWS refused the key; `off_seen` records that a tick saw every AWS machine off after the refusal."""

    code: str
    at: int
    off_seen: bool


@dataclass(frozen=True)
class NoKeyRefusal:
    """No refusal is recorded, so the controller may call AWS."""


def read(directory: Path) -> KeyRefused | NoKeyRefusal:
    """Read the refusal; an unreadable record holds the calls, as a refusal does."""
    try:
        row = ledger.mapping(cast(object, json.loads((directory / RECORD_NAME).read_text())))
        off_seen = row.get('off_seen')
        if not isinstance(off_seen, bool):
            raise ValueError('off_seen is not a boolean')
        return KeyRefused(ledger.text(row, 'code'), ledger.instant(row, 'at'), off_seen)
    except FileNotFoundError:
        return NoKeyRefusal()
    except (OSError, ValueError):
        return KeyRefused(UNREADABLE_CODE, 0, False)


def write(directory: Path, refusal: KeyRefused) -> None:
    """Replace the record with this refusal."""
    write_text_atomic(directory / RECORD_NAME, json.dumps(
        {'code': refusal.code, 'at': refusal.at, 'off_seen': refusal.off_seen}, sort_keys=True) + '\n')


def clear(directory: Path) -> None:
    (directory / RECORD_NAME).unlink(missing_ok=True)


def status_line(directory: Path) -> str | None:
    """Give the /build:status line of a recorded refusal, or None while AWS calls run."""
    refusal = read(directory)
    if isinstance(refusal, NoKeyRefusal):
        return None
    if refusal.at == 0:
        return f'aws: {REFUSED_REASON} ({refusal.code})'
    return f'aws: {REFUSED_REASON} ({refusal.code}, since {datetime.fromtimestamp(refusal.at, user_zone.user_zone()):%H:%M %Z})'


def send_notice(settings_path: Path, refusal: KeyRefused) -> bool:
    """Send one message for this refusal to the cost recipient; the key keeps it to one for each refusal."""
    from scripts.aws_target.config import read_settings

    settings = read_settings(settings_path)
    refused_at = datetime.fromtimestamp(refusal.at, user_zone.user_zone())
    repeat_minutes = (datetime.max - datetime.min) // timedelta(minutes=1) + 1
    message = f'{REFUSED_REASON} ({refusal.code}, {refused_at:%H:%M %Z}).'
    try:
        result = subprocess.run(session_send.send_argv(
            '--to', settings.cost_explorer_change_recipient, '--from', 'aws-key-refusal',
            '--key', f'aws-key-refused:{refusal.at}', '--repeat-minutes', str(repeat_minutes), '--text', message),
            capture_output=True, text=True, timeout=settings.notification_timeout_s, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.startswith(('SENT:', 'SKIPPED:'))

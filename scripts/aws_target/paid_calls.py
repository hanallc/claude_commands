"""Count the paid S3 requests that natedev makes in each UTC day (List 947).

Each counted request adds one byte to the file of its UTC day, so the file size is the count.
The folder keeps today and the day before. The box writes S3 from its own side; those requests are not counted.
A count failure never stops the AWS call.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
import os
from pathlib import Path
import sys

# S3 bills each request except a delete and a stopped multipart upload.
FREE_S3_OPERATIONS = ('delete-', 'abort-multipart-upload')


def count_folder() -> Path:
    from scripts.build_targets.target_config import ssh_target_state_directory

    return ssh_target_state_directory('aws') / 'paid_calls' / 's3'


def utc_day(now: float) -> date:
    return datetime.fromtimestamp(now, UTC).date()


def count_s3_request(operation: str, now: float, folder: Path | None = None) -> None:
    """Add one request to the count of its UTC day; a free operation adds nothing."""
    if operation.startswith(FREE_S3_OPERATIONS):
        return
    folder = count_folder() if folder is None else folder
    day = utc_day(now)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(folder / f'{day.isoformat()}.count', os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            _ = os.write(descriptor, b'\n')
            first = os.fstat(descriptor).st_size == 1
        finally:
            os.close(descriptor)
        if first:
            # The first request of a day removes the counts older than the day before.
            oldest = f'{(day - timedelta(days=1)).isoformat()}.count'
            for path in folder.glob('*.count'):
                if path.name < oldest:
                    path.unlink(missing_ok=True)
    except OSError as error:
        print(f'aws_target: cannot count the S3 request {operation}: {error!r}', file=sys.stderr)


def s3_requests(day: date, folder: Path | None = None) -> int:
    """Give the count of S3 requests that natedev made in one UTC day."""
    path = (count_folder() if folder is None else folder) / f'{day.isoformat()}.count'
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def main() -> int:
    from scripts.lib import machines

    today = utc_day(datetime.now(UTC).timestamp())
    for day in (today - timedelta(days=1), today):
        print(f'{day.isoformat()} (UTC): {s3_requests(day)} S3 requests from {machines.this_machine()}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

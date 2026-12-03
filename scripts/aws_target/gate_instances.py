"""List gate boxes that AWS still shows as not terminated."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
import subprocess
import sys

from scripts.aws_target import cloud_gate, ledger
from scripts.aws_target.aws_cli import AwsCli, AwsExecutor, AwsUnavailable, execute_command
from scripts.aws_target.config import account_settings_path, configured_regions
from scripts.lib import conf, user_zone


STATES = ('pending', 'running', 'shutting-down', 'stopping', 'stopped')
DESCRIBE_ARGUMENTS = (
    '--filters', 'Name=tag:Workload,Values=cloud-claude-gate',
    'Name=instance-state-name,Values=' + ','.join(STATES), '--no-paginate',
)


@dataclass(frozen=True)
class GateInstance:
    region: str
    instance_type: str
    state: str
    launched_at: datetime


@dataclass(frozen=True)
class RegionRead:
    region: str
    boxes: tuple[GateInstance, ...]


@dataclass(frozen=True)
class RegionNotRead:
    region: str
    error_kind: str


def _box(region: str, row: dict[str, object]) -> GateInstance:
    state = ledger.text(ledger.mapping(row.get('State')), 'Name')
    launched_at = datetime.fromisoformat(ledger.text(row, 'LaunchTime'))
    if state not in STATES or launched_at.tzinfo is None:
        raise AwsUnavailable('describe-instances: invalid state or launch time')
    return GateInstance(region, ledger.text(row, 'InstanceType'), state, launched_at)


def read_region(api: AwsCli) -> RegionRead | RegionNotRead:
    boxes: list[GateInstance] = []
    seen_tokens: set[str] = set()
    cursor: tuple[str, ...] = ()
    try:
        while True:
            reply = api.call('describe-instances', *DESCRIBE_ARGUMENTS, *cursor)
            for reservation in ledger.rows(reply, 'Reservations'):
                boxes.extend(_box(api.region, row) for row in ledger.rows(reservation, 'Instances'))
            token = reply.get('NextToken')
            if token is None or token == '':
                return RegionRead(api.region, tuple(boxes))
            if not isinstance(token, str) or token in seen_tokens:
                raise AwsUnavailable('describe-instances: invalid page token')
            seen_tokens.add(token)
            cursor = ('--next-token', token)
    except (AwsUnavailable, OSError, ValueError, subprocess.SubprocessError) as error:
        return RegionNotRead(api.region, type(error).__name__)


def main(*, execute: AwsExecutor = execute_command) -> int:
    try:
        settings = cloud_gate.settings()
        regions = tuple(dict.fromkeys(configured_regions(settings)))
        if not regions:
            raise ValueError('No AWS regions configured')
        profile = conf.read(account_settings_path()).text('credentials_profile')
        api = AwsCli(profile, regions[0], settings.number('api_timeout_s'), execute)
        zone = user_zone.user_zone()
    except (OSError, ValueError) as error:
        print(f'gate_instances: not read: {type(error).__name__}', file=sys.stderr)
        return 2

    with ThreadPoolExecutor(max_workers=len(regions)) as pool:
        results = tuple(pool.map(read_region, map(api.in_region, regions)))

    boxes: list[GateInstance] = []
    regions_read = 0
    for result in results:
        if isinstance(result, RegionNotRead):
            print(f'{result.region}: not read: {result.error_kind}', file=sys.stderr)
        else:
            regions_read += 1
            boxes.extend(result.boxes)

    for box in sorted(boxes, key=lambda row: row.launched_at):
        launched = box.launched_at.astimezone(zone).strftime('%Y-%m-%d %H:%M:%S %Z')
        print(f'{box.region}  {box.instance_type}  {box.state}  launched {launched}')
    print(f'{len(boxes)} gate boxes not terminated in {regions_read} regions')
    return 2 if regions_read != len(regions) else int(bool(boxes))


if __name__ == '__main__':
    raise SystemExit(main())

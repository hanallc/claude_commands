"""Remove the old Hana machine: its Spot box, data disk, stack, control bucket, images, and local records."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import shutil

from scripts.aws_target import ledger, remote, teardown
from scripts.aws_target.aws_target import AwsCli, AwsUnavailable

SETUP = Path('hana/setup.json')
LIVE_REQUEST_STATES = ('open', 'active', 'disabled')
LIVE_BOX_STATES = 'pending,running,stopping,stopped,shutting-down'
DELETE_BATCH = 1000
APPROVAL = 'Run deploy.py down --workload hana --approve-destroy to remove these parts and the local Hana records.'


class HanaRemovalRefused(ValueError):
    """The saved Hana identity does not prove that a part belongs to the Hana machine."""


@dataclass(frozen=True)
class HanaParts:
    """The Hana identity that the old setup saved in hana/setup.json."""

    region: str
    stack: str
    deployment: str
    instance: str
    spot_request: str
    data_volume: str
    bucket: str


def saved_parts(directory: Path, gate_stack: str) -> HanaParts | None:
    """Read the saved Hana identity; refuse one that names the gate stack."""
    path = directory / SETUP
    if not path.exists():
        return None
    saved = remote.read_record(path)
    parts = HanaParts(*(str(saved.get(key, '')) for key in (
        'region', 'stack', 'deployment', 'instance', 'spot_request', 'data_volume', 'bucket')))
    if not (parts.region and parts.stack and parts.deployment):
        raise HanaRemovalRefused('hana/setup.json lacks the region, stack, or deployment')
    if parts.stack == gate_stack:
        raise HanaRemovalRefused('hana/setup.json names the gate stack')
    if parts.bucket and not parts.bucket.startswith(parts.stack + '-'):
        raise HanaRemovalRefused('the saved control bucket does not belong to the Hana stack')
    return parts


def _missing(error: AwsUnavailable, *codes: str) -> bool:
    return any(code in str(error) for code in codes)


def _request(api: AwsCli, parts: HanaParts) -> dict[str, object] | None:
    if not parts.spot_request:
        return None
    try:
        rows = ledger.rows(api.call('describe-spot-instance-requests', '--spot-instance-request-ids',
                                    parts.spot_request), 'SpotInstanceRequests')
    except AwsUnavailable as error:
        if _missing(error, 'InvalidSpotInstanceRequestID.NotFound'):
            return None
        raise
    return next((row for row in rows if row.get('SpotInstanceRequestId') == parts.spot_request), None)


def _boxes(api: AwsCli, parts: HanaParts) -> dict[str, dict[str, object]]:
    """Read live boxes by saved id, by deployment tag, and by request; a box the request starts again has no tags."""
    filters = [f'Name=tag:HanaDeployment,Values={parts.deployment}']
    if parts.instance:
        filters.append(f'Name=instance-id,Values={parts.instance}')
    if parts.spot_request:
        filters.append(f'Name=spot-instance-request-id,Values={parts.spot_request}')
    boxes: dict[str, dict[str, object]] = {}
    for item in filters:
        reply = api.call('describe-instances', '--filters', item, 'Name=instance-state-name,Values=' + LIVE_BOX_STATES)
        for reservation in ledger.rows(reply, 'Reservations'):
            for row in ledger.rows(reservation, 'Instances'):
                boxes[ledger.text(row, 'InstanceId')] = row
    return boxes


def _tags(row: dict[str, object], key: str = 'Tags') -> dict[str, str]:
    return {ledger.text(tag, 'Key'): str(tag.get('Value', '')) for tag in ledger.rows(row, key)} if key in row else {}


def _volume(api: AwsCli, parts: HanaParts) -> dict[str, object] | None:
    if not parts.data_volume:
        return None
    try:
        rows = ledger.rows(api.call('describe-volumes', '--volume-ids', parts.data_volume), 'Volumes')
    except AwsUnavailable as error:
        if _missing(error, 'InvalidVolume.NotFound'):
            return None
        raise
    volume = next((row for row in rows if row.get('VolumeId') == parts.data_volume), None)
    if volume is not None and _tags(volume).get('HanaDeployment') != parts.deployment:
        raise HanaRemovalRefused('the saved data disk lacks the Hana deployment tag')
    return volume


def _stack(api: AwsCli, parts: HanaParts) -> dict[str, object] | None:
    try:
        rows = ledger.rows(api.call('describe-stacks', '--stack-name', parts.stack, service='cloudformation'), 'Stacks')
    except AwsUnavailable as error:
        if _missing(error, 'does not exist'):
            return None
        raise
    return rows[0] if rows else None


def _bucket_keys(api: AwsCli, parts: HanaParts) -> list[str] | None:
    """Return every object key, or None when the bucket is gone; refuse a bucket without the Hana tags."""
    if not parts.bucket:
        return None
    try:
        tags = _tags(api.call('get-bucket-tagging', '--bucket', parts.bucket, service='s3api'), 'TagSet')
    except AwsUnavailable as error:
        if _missing(error, 'NoSuchBucket'):
            return None
        raise
    if tags.get('HanaDeployment') != parts.deployment or tags.get('Workload') != 'hana':
        raise HanaRemovalRefused('the saved control bucket lacks the Hana deployment tags')
    keys: list[str] = []
    token: list[str] = []
    while True:
        page = api.call('list-objects-v2', '--bucket', parts.bucket, *token, service='s3api')
        # An empty page has no Contents key.
        keys += [ledger.text(row, 'Key') for row in ledger.rows(page, 'Contents')] if 'Contents' in page else []
        if not page.get('NextContinuationToken'):
            return keys
        token = ['--continuation-token', ledger.text(page, 'NextContinuationToken')]


def _images(api: AwsCli, tag: tuple[str, str]) -> list[dict[str, object]]:
    reply = api.call('describe-images', '--owners', 'self', '--filters', 'Name=name,Values=nixos-hana-*',
                     f'Name=tag:{tag[0]},Values={tag[1]}')
    return sorted(ledger.rows(reply, 'Images'), key=lambda row: ledger.text(row, 'ImageId'))


def list_parts(api: AwsCli, parts: HanaParts, tag: tuple[str, str]) -> None:
    """Print each Hana part with its live state. This reads only."""
    print(f'down --workload hana: Hana parts in {api.region}; this list removes nothing')
    request = _request(api, parts)
    print(f"Spot request {parts.spot_request or 'not saved'}: "
          + (str(request.get('State', 'unknown')) if request else 'gone'))
    boxes = _boxes(api, parts)
    for instance, row in sorted(boxes.items()):
        state = str(ledger.mapping(row.get('State', {})).get('Name', 'unknown'))
        charge = '; no compute charge while stopped' if state == 'stopped' else ''
        print(f"Hana box {instance}: {state}, {row.get('InstanceType', 'unknown type')}{charge}")
    if not boxes:
        print('Hana box: none live')
    volume = _volume(api, parts)
    print(f"Data disk {parts.data_volume or 'not saved'}: " + (
        f"{volume.get('State', 'unknown')}, {volume.get('Size', '?')} GiB {volume.get('VolumeType', '')}".rstrip()
        if volume else 'gone'))
    stack = _stack(api, parts)
    print(f'Stack {parts.stack}: ' + (str(stack.get('StackStatus', 'unknown')) if stack else 'gone'))
    keys = _bucket_keys(api, parts)
    print(f"Control bucket {parts.bucket or 'not saved'}: " + (f'{len(keys)} objects' if keys is not None else 'gone'))
    images = _images(api, tag)
    for row in images:
        sizes = ', '.join(f"{ledger.text(ledger.mapping(mapping['Ebs']), 'SnapshotId')} "
                          + f"({ledger.mapping(mapping['Ebs']).get('VolumeSize', '?')} GiB)"
                          for mapping in ledger.rows(row, 'BlockDeviceMappings') if 'Ebs' in mapping)
        print(f"Image {ledger.text(row, 'ImageId')} {row.get('Name', '')}: snapshots {sizes or 'none'}")
    if not images:
        print('Hana images: none')
    print('Monthly cost: not known here; the disk and snapshot sizes are above.')
    print(APPROVAL)


def remove(api: AwsCli, parts: HanaParts, tag: tuple[str, str], directory: Path, *, wait_s: float) -> None:
    """Remove every Hana part in order; each step skips a part already gone, so a rerun finishes the work."""
    request = _request(api, parts)
    # A persistent request starts a box again after a terminate, so cancel it first.
    if request and request.get('State') in LIVE_REQUEST_STATES:
        _ = api.call('cancel-spot-instance-requests', '--spot-instance-request-ids', parts.spot_request)
        print('removed: Hana Spot request')
    boxes = sorted(_boxes(api, parts))
    if boxes:
        _ = api.call('terminate-instances', '--instance-ids', *boxes)
        _ = api.call('wait', 'instance-terminated', '--instance-ids', *boxes, timeout_s=wait_s)
        print(f'removed: {len(boxes)} Hana box')
    request = _request(api, parts)
    if (request and request.get('State') in LIVE_REQUEST_STATES) or _boxes(api, parts):
        raise HanaRemovalRefused('a Hana Spot request or box stays live; run the same command again')
    if _volume(api, parts) is not None:
        _ = api.call('delete-volume', '--volume-id', parts.data_volume)
        _ = api.call('wait', 'volume-deleted', '--volume-ids', parts.data_volume, timeout_s=wait_s)
        print('removed: Hana data disk')
    if _stack(api, parts) is not None:
        _ = api.call('delete-stack', '--stack-name', parts.stack, service='cloudformation')
        _ = api.call('wait', 'stack-delete-complete', '--stack-name', parts.stack,
                     service='cloudformation', timeout_s=wait_s)
        print('removed: Hana stack')
    keys = _bucket_keys(api, parts)
    if keys is not None:
        for start in range(0, len(keys), DELETE_BATCH):
            _ = api.call('delete-objects', '--bucket', parts.bucket, '--delete', json.dumps(
                {'Objects': [{'Key': key} for key in keys[start:start + DELETE_BATCH]], 'Quiet': True}), service='s3api')
        _ = api.call('delete-bucket', '--bucket', parts.bucket, service='s3api')
        print('removed: Hana control bucket')
    if teardown.remove_hana_images(api, directory, teardown.TaggedHanaImages(*tag), keep_images=set(),
                                   keep_snapshots=set(), approve_destroy=True):
        print('removed: Hana images and snapshots')
    if (directory / 'hana').exists():
        shutil.rmtree(directory / 'hana')
    print('removed: local Hana records')

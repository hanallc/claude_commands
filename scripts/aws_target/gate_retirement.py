"""Retire saved regional gate stacks after the reduced gate deployment."""
from collections import Counter
from dataclasses import dataclass
from enum import StrEnum
import json
from pathlib import Path
import re
import subprocess
from typing import cast

from scripts.aws_target import ledger, remote, spot_end, teardown
from scripts.aws_target.aws_cli import AwsCli, AwsUnavailable, aws_error_code
from scripts.aws_target.config import gate_regions
from scripts.lib.atomic_file import write_text_atomic


class RetirementRefused(ValueError):
    """The saved records or AWS do not permit retirement."""


@dataclass(frozen=True)
class SavedGateStack:
    region: str
    name: str
    stack_id: str


class StackDeletion(StrEnum):
    READY = 'ready'
    IN_PROGRESS = 'DELETE_IN_PROGRESS'
    COMPLETE = 'DELETE_COMPLETE'


@dataclass(frozen=True)
class GateRetirement:
    directory: Path
    names: dict[str, object]
    regions: tuple[str, ...]

    @classmethod
    def read(cls, directory: Path, home: str) -> 'GateRetirement':
        kept = gate_regions(home)
        try:
            names = remote.read_record(directory / 'regional-stacks.json')
        except FileNotFoundError:
            names = {}
        regions = tuple(sorted(set(names).difference(kept)))
        if any(not re.fullmatch(r'[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+', region) for region in regions):
            raise RetirementRefused('The saved regional stack record has an invalid region.')
        return cls(directory, names, regions)

    def run(self, api: AwsCli, home_name: str, home_stack_id: str, template: dict[str, object],
            wait_s: float) -> None:
        caller = ledger.text(_read(api, 'sts', 'get-caller-identity'), 'Account')
        home = re.fullmatch(r'arn:([a-z0-9-]+):cloudformation:([a-z0-9-]+):([0-9]{12}):stack/([a-zA-Z0-9-]+)/[a-zA-Z0-9-]+',
                            home_stack_id)
        if not home or home.groups()[1:] != (api.region, caller, home_name):
            raise RetirementRefused('The administrator or home stack differs from the saved build account.')
        partition = home[1]
        manifest = remote.read_record(self.directory / 'gate-deployment.json')
        if any(ledger.text(row, 'region') in self.regions for row in ledger.rows(manifest, 'regions')):
            raise RetirementRefused('The gate manifest still lists a retire region. Deploy the kept regions first.')

        digest_path = self.directory / 'regional-stack-digests.json'
        digests = remote.read_record(digest_path)
        allowed = _resource_types(template)
        verified: list[tuple[SavedGateStack, StackDeletion]] = []
        for region in self.regions:
            try:
                name = ledger.text(self.names, region)
                if name != f'{home_name}-gates-{region}':
                    raise RetirementRefused('The saved name does not identify a regional gate stack.')
                stack_id = ledger.text(ledger.mapping(digests[region]), 'StackId') if region in digests else ''
                prefix = f'arn:{partition}:cloudformation:{region}:{caller}:stack/{name}/'
                if not re.fullmatch(re.escape(prefix) + r'[a-zA-Z0-9-]+', stack_id):
                    raise RetirementRefused('The saved regional StackId is missing or does not match.')
                stack = SavedGateStack(region, name, stack_id)
                verified.append((stack, _preflight(api.in_region(region), stack, allowed)))
            except ValueError as error:
                raise RetirementRefused(f'{region}: {error}') from None

        for region in self.regions:
            try:
                _report_storage(api.in_region(region), 'before delete')
            except RetirementRefused as error:
                raise RetirementRefused(f'{region}: {error}') from None
        done: list[str] = []
        for stack, stage in verified:
            region = stack.region
            target = api.in_region(region)
            try:
                if region in gate_regions(api.region):
                    raise RetirementRefused('The region is now in the configured gate regions.')
                if stage is not StackDeletion.COMPLETE:
                    _delete(target, stack, stage, wait_s)
                if _stack_status(target, stack) != StackDeletion.COMPLETE:
                    raise RetirementRefused('CloudFormation did not confirm DELETE_COMPLETE.')
                done.append(region)
                print(f'{region}: DELETE_COMPLETE', flush=True)
                _report_storage(target, 'after delete')
                _prune_records(self.directory, self.names, digest_path, digests, region)
            except (OSError, ValueError, KeyboardInterrupt) as error:
                pending = [name for name in self.regions if name not in done]
                print('Retired regions done: ' + (', '.join(done) or 'none'), flush=True)
                print('Retired regions not done: ' + (', '.join(pending) or 'none'), flush=True)
                reason = 'interrupted' if isinstance(error, KeyboardInterrupt) else str(error)
                raise RetirementRefused(f'{region}: {reason}') from None


def _read(api: AwsCli, service: str, operation: str, *arguments: str) -> dict[str, object]:
    try:
        return api.call(operation, *arguments, service=service)
    except (AwsUnavailable, subprocess.SubprocessError) as error:
        code = aws_error_code(error) if isinstance(error, AwsUnavailable) else type(error).__name__
        raise RetirementRefused(f'{operation} failed ({code or "unavailable"}).') from None


def _resource_types(template: dict[str, object]) -> dict[str, str]:
    return {name: ledger.text(ledger.mapping(resource), 'Type')
            for name, resource in ledger.mapping(template.get('Resources')).items()}


def _stack_status(api: AwsCli, stack: SavedGateStack) -> str:
    reply = _read(api, 'cloudformation', 'list-stacks')
    matches: list[str] = []
    for row in ledger.rows(reply, 'StackSummaries'):
        if row.get('StackName') != stack.name:
            continue
        status = ledger.text(row, 'StackStatus')
        if row.get('StackId') == stack.stack_id:
            matches.append(status)
        elif status != StackDeletion.COMPLETE:
            raise RetirementRefused('The named stack has a different StackId.')
    if len(matches) != 1:
        raise RetirementRefused('CloudFormation did not return the saved stack name and StackId.')
    return matches[0]


def _preflight(api: AwsCli, stack: SavedGateStack, allowed: dict[str, str]) -> StackDeletion:
    status = _stack_status(api, stack)
    if status not in ('CREATE_COMPLETE', 'UPDATE_COMPLETE', 'UPDATE_ROLLBACK_COMPLETE',
                      'ROLLBACK_COMPLETE', 'DELETE_FAILED', StackDeletion.IN_PROGRESS, StackDeletion.COMPLETE):
        raise RetirementRefused('The stack status does not permit retirement.')
    if status != StackDeletion.COMPLETE:
        template = _read(api, 'cloudformation', 'get-template', '--stack-name', stack.stack_id)
        body = ledger.mapping(cast(object, json.loads(ledger.text(template, 'TemplateBody'))))
        if not _resource_types(body).items() <= allowed.items():
            raise RetirementRefused('The stack template contains a resource outside the regional gate template.')
    resources = ledger.rows(_read(api, 'cloudformation', 'list-stack-resources',
                                  '--stack-name', stack.stack_id), 'StackResourceSummaries')
    groups: list[str] = []
    for row in resources:
        logical_id = ledger.text(row, 'LogicalResourceId')
        if allowed.get(logical_id) != ledger.text(row, 'ResourceType'):
            raise RetirementRefused('The stack contains a resource outside the regional gate template.')
        if logical_id == 'GateSecurityGroup' and row.get('PhysicalResourceId'):
            groups.append(ledger.text(row, 'PhysicalResourceId'))
    if not groups and status in ('CREATE_COMPLETE', 'UPDATE_COMPLETE', 'UPDATE_ROLLBACK_COMPLETE'):
        raise RetirementRefused('The stack has no gate security group to check for pending Spot requests.')
    instances = _read(api, 'ec2', 'describe-instances', '--filters',
                      'Name=tag:Workload,Values=cloud-claude-gate',
                      'Name=instance-state-name,Values=' + spot_end.LIVE_BOX_STATES)
    if any(ledger.rows(group, 'Instances') for group in ledger.rows(instances, 'Reservations')):
        raise RetirementRefused('A gate instance remains in the region.')
    for group in groups:
        requests = _read(api, 'ec2', 'describe-spot-instance-requests', '--filters',
                         'Name=network-interface.group-id,Values=' + group, 'Name=state,Values=open,active',
                         '--query', '{SpotInstanceRequests: SpotInstanceRequests[].{State:State}}')
        if ledger.rows(requests, 'SpotInstanceRequests'):
            raise RetirementRefused('A Spot request remains for the gate security group.')
    if status in (StackDeletion.IN_PROGRESS, StackDeletion.COMPLETE):
        return StackDeletion(status)
    return StackDeletion.READY


def _delete(api: AwsCli, stack: SavedGateStack, stage: StackDeletion, wait_s: float) -> None:
    try:
        teardown.delete_regional_stack(api, stack.stack_id, timeout_s=wait_s,
                                      already_deleting=stage is StackDeletion.IN_PROGRESS)
    except (AwsUnavailable, subprocess.SubprocessError) as error:
        code = aws_error_code(error) if isinstance(error, AwsUnavailable) else type(error).__name__
        raise RetirementRefused(f'CloudFormation delete or wait failed ({code or "unavailable"}).') from None


def _report_storage(api: AwsCli, phase: str) -> None:
    try:
        snapshots = ledger.rows(_read(api, 'ec2', 'describe-snapshots', '--owner-ids', 'self'), 'Snapshots')
        volumes = ledger.rows(_read(api, 'ec2', 'describe-volumes'), 'Volumes')
        logs = ledger.rows(_read(api, 'logs', 'describe-log-groups'), 'logGroups')
        buckets = ledger.rows(_read(api, 's3api', 'list-buckets', '--bucket-region', api.region,
                                    '--page-size', '100'), 'Buckets')
        capacity: Counter[str] = Counter()
        for volume in volumes:
            capacity[ledger.text(volume, 'VolumeType')] += ledger.nonnegative_integer(volume, 'Size')
        counts = {
            'snapshots_by_tier': Counter(ledger.text(row, 'StorageTier') for row in snapshots),
            'volumes': len(volumes),
            'volume_gib_by_type': capacity,
            'log_groups': len(logs),
            'log_stored_bytes': sum(ledger.nonnegative_integer(row, 'storedBytes') for row in logs),
            'general_purpose_buckets': len(buckets),
        }
    except ValueError as error:
        raise RetirementRefused(f'{phase} storage read failed ({error})') from None
    print(f'{api.region}: {phase} {json.dumps(counts, sort_keys=True)}', flush=True)


def _prune_records(directory: Path, names: dict[str, object], digest_path: Path,
                   digests: dict[str, object], region: str) -> None:
    stack_path = directory / 'regional-stacks.json'
    remaining_names = {name: value for name, value in names.items() if name != region}
    remaining_digests = {name: value for name, value in digests.items() if name != region}
    write_text_atomic(stack_path, json.dumps(remaining_names, sort_keys=True) + '\n', new_file_mode=0o600)
    try:
        write_text_atomic(digest_path, json.dumps(remaining_digests, sort_keys=True) + '\n', new_file_mode=0o600)
    except (OSError, KeyboardInterrupt):
        write_text_atomic(stack_path, json.dumps(names, sort_keys=True) + '\n', new_file_mode=0o600)
        raise
    del names[region]
    del digests[region]

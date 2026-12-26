"""Exercise guarded deployment with a private AWS executable and no network."""
from __future__ import annotations

from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
import fcntl
from fnmatch import fnmatchcase
from functools import lru_cache
from io import StringIO
import json
import math
import os
from pathlib import Path
import re
import runpy
import shlex
import shutil
import subprocess
import sys
import threading
import time
from types import CodeType, SimpleNamespace
from typing import ClassVar, cast, override
from unittest import mock


from scripts.alerts import switch
from scripts.aws_target import gpu_trial_records
from scripts.aws_target import admin_secrets, aws_cli, aws_target, aws_trial, box, config as aws_config, deploy, gate_box, gate_probe, gpu_size_trial, ledger, plan_identity, plan_run, quota_requests, remote
from scripts.aws_target import aws_page, cloud_gate, gate_retirement, gate_source, teardown
from scripts.aws_target.controller_lock import account_stack_lock
from scripts.aws_target import machines
from scripts.aws_target.test_machines import machine_entries
from scripts.aws_target.ledger_test_support import CostFixture, account_reply, text_setting
from scripts.aws_target.measurement_test_support import DAY, narrow
from scripts.aws_target.test_box import SYSTEM, FakeTailnet, write_aws_claim
from scripts.lint.memory_test_support import write_config_fixture, write_private_build_roots
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib import atomic_file, conf, file_lock, user_zone
from scripts.mac_test import mac_test
from scripts.review_links import machines_page
from scripts.build_targets import target_config
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


QUOTA_PLAN_KEY = plan_identity.PlanCredentials('AKIAFIXTUREEXAMPLE00', 'Fixture000' * 4,
                                               plan_identity.PlanAccount('aws', '123456789012'))


FAKE_AWS = r'''import datetime, json, os, pathlib, sys
root = pathlib.Path(os.environ['DEPLOY_FIXTURE'])
args = sys.argv[1:]
service_index = args.index('--region') + 2
service = args[service_index]
operation = args[service_index + 1]
if service == 'ssm' and os.environ.get('BOX_FIXTURE'):
    import runpy
    sys.argv = [str(root / 'box-aws'), *args]
    runpy.run_path(sys.argv[0], run_name='__main__')
    sys.exit(0)
if (root / ('fail-down-' + operation)).exists():
    print('fixture removal failure: ' + operation, file=sys.stderr)
    sys.exit(1)
state_path = root / 'fake-stack.json'
state = json.loads(state_path.read_text()) if state_path.exists() else {}
clock = int((root / 'clock').read_text())
book = root / 'state/cost-ledger.json'
evidence = json.loads(book.read_text()) if book.exists() else {}
with (root / 'commands.jsonl').open('a') as output:
    output.write(json.dumps({'args': args if '--profile' in args else ['--profile', 'environment', *args], 'decision': evidence.get('decision', {}),
                             'compute_requests': evidence.get('compute_requests', [])}) + '\n')
def reply(value):
    print(json.dumps(value))
override = root / (operation + '.json')
if '--bucket' in args:
    bucket_override = root / (operation + '-' + args[args.index('--bucket') + 1] + '.json')
    if bucket_override.exists():
        override = bucket_override
if override.exists():
    reply(json.loads(override.read_text()))
    sys.exit(0)
keys_path = root / 'fake-keys.json'
keys = json.loads(keys_path.read_text()) if keys_path.exists() else ['FIXTUREOLDKEY0000000']
if service == 'sts' and operation == 'get-caller-identity':
    if '--profile' not in args:
        reply({'Account': '123456789012'})
        sys.exit(0)
    import configparser
    credentials = configparser.ConfigParser()
    credentials.read(os.environ['AWS_SHARED_CREDENTIALS_FILE'])
    profile = args[args.index('--profile') + 1]
    valid = credentials.get(profile, 'aws_access_key_id', fallback='') == 'FIXTURENEWKEY0000000'
    if not valid or (root / 'fail-scaler').exists():
        print('The profile is not ready', file=sys.stderr)
        sys.exit(1)
    reply({'Arn': 'arn:aws:iam::123456789012:user/build-scaler'})
elif service == 'iam' and operation == 'get-user':
    if (root / 'deleted-stack').exists() or (root / 'deleted-scaler').exists():
        print('NoSuchEntity', file=sys.stderr); sys.exit(1)
    user = args[args.index('--user-name') + 1]
    reply({'User': {'Arn': 'arn:aws:iam::123456789012:user/' + user, 'UserId': 'user-fixture'}})
elif service == 'cloudformation' and operation == 'describe-stack-resource':
    logical = args[args.index('--logical-resource-id') + 1]
    reply({'StackResourceDetail': {'PhysicalResourceId': state['outputs']['InstanceId'] if logical == 'Instance' else 'build-scaler'}})
elif service == 'cloudformation' and operation == 'wait':
    if (root / ('fail-wait-' + args[service_index + 2])).exists():
        print('fixture wait failed', file=sys.stderr); sys.exit(1)
    reply({})
elif service == 'cloudformation' and operation == 'get-template':
    reply({'TemplateBody': json.loads((root / 'live-template.json').read_text())})
elif service == 'cloudformation' and operation == 'describe-stack-events':
    reply({'StackEvents': []})
elif service == 'cloudformation' and operation == 'delete-change-set':
    name = args[args.index('--change-set-name') + 1]
    (root / ('update-change-set.json' if name.startswith('update-') else 'change-set.json')).unlink(missing_ok=True); reply({})
elif service == 'cloudformation' and operation == 'describe-change-set':
    change = root / ('update-change-set.json' if args[args.index('--change-set-name') + 1].startswith('update-') else 'change-set.json')
    if not change.exists():
        print('ChangeSetNotFound: does not exist', file=sys.stderr); sys.exit(1)
    reply(json.loads(change.read_text()))
elif service == 'cloudformation' and operation == 'create-change-set':
    name = args[args.index('--stack-name') + 1]
    stack_id = 'arn:aws:cloudformation:us-east-1:123456789012:stack/' + name + '/fixture-id'
    updating = args[args.index('--change-set-type') + 1] == 'UPDATE'
    if updating:
        stack_id = state['stack_id']
    (root / 'reserved-stack').write_text(stack_id)
    change = root / ('update-change-set.json' if updating else 'change-set.json')
    assert not change.exists() or updating, 'duplicate change-set name'
    if updating:
        names = root / 'update-names.json'
        used = json.loads(names.read_text()) if names.exists() else []
        change_name = args[args.index('--change-set-name') + 1]
        assert change_name not in used, 'duplicate update name'
        names.write_text(json.dumps([*used, change_name]))
    change.write_text(json.dumps({'StackId': stack_id, 'Status': 'CREATE_COMPLETE', 'Changes': [],
                                 'Parameters': json.loads(args[args.index('--parameters') + 1]),
                                 'Template': json.loads(pathlib.Path(args[args.index('--template-body') + 1].removeprefix('file://')).read_text())}))
    if updating and (root / 'update-plan.json').exists():
        value = json.loads(change.read_text())
        value.update(json.loads((root / 'update-plan.json').read_text()))
        change.write_text(json.dumps(value))
    if (root / 'lose-create-reply').exists():
        print('lost CREATE response', file=sys.stderr); sys.exit(1)
    reply({'StackId': stack_id})
elif service == 'iam' and operation == 'create-access-key':
    keys.append('FIXTURENEWKEY0000000')
    keys_path.write_text(json.dumps(keys))
    reply({'AccessKey': {'AccessKeyId': 'FIXTURENEWKEY0000000', 'SecretAccessKey': 'fixture-secret-only-in-credentials'}})
elif service == 'iam' and operation == 'list-access-keys':
    if (root / 'deleted-stack').exists():
        print('NoSuchEntity', file=sys.stderr); sys.exit(1)
    reply({'AccessKeyMetadata': [{'AccessKeyId': key} for key in keys]})
elif service == 'iam' and operation == 'delete-access-key':
    keys.remove(args[args.index('--access-key-id') + 1])
    keys_path.write_text(json.dumps(keys))
    reply({})
elif service == 'cloudformation' and operation == 'describe-stacks':
    if not state and ((root / 'review-stack').exists() or (root / 'change-set.json').exists()):
        reply({'Stacks': [{'StackStatus': 'REVIEW_IN_PROGRESS', 'StackId': (root / 'reserved-stack').read_text() if (root / 'reserved-stack').exists() else ''}]})
        sys.exit(0)
    if not state or args[args.index('--stack-name') + 1] not in (state.get('stack_name'), state.get('stack_id')):
        print('ValidationError: Stack does not exist', file=sys.stderr)
        sys.exit(1)
    reply({'Stacks': [{'StackId': state.get('stack_id'), 'StackStatus': state.get('status', 'UPDATE_COMPLETE'),
        'Parameters': [{'ParameterKey': k, 'ParameterValue': v} for k, v in state.get('parameters', {}).items()], 'Outputs': [
        {'OutputKey': key, 'OutputValue': value} for key, value in state['outputs'].items()]}]})
elif service == 'cloudformation' and operation == 'delete-stack':
    state_path.unlink(); (root / 'deleted-stack').touch(); reply({})
elif service == 'cloudformation' and operation in ('deploy', 'execute-change-set'):
    if operation == 'execute-change-set':
        change = json.loads((root / 'update-change-set.json').read_text())
        params = {row['ParameterKey']: state.get('parameters', {}).get(row['ParameterKey'], 'previous-bootstrap')
                  if row.get('UsePreviousValue') else row['ParameterValue'] for row in change['Parameters']}
    else:
        start = args.index('--parameter-overrides') + 1
        params = dict(word.split('=', 1) for word in args[start:] if '=' in word)
    owner = json.loads((root / 'state/deployment.json').read_text())
    outputs = {'BudgetName': params['BudgetName'] or owner['stack'] + '-monthly-' + params['DeploymentId']}
    outputs.update({key: value for key, value in state.get('outputs', {}).items() if key.startswith('Gate')})
    if operation == 'execute-change-set':
        (root / 'live-template.json').write_text(json.dumps(change['Template']))
    owner = json.loads((root / 'state/deployment.json').read_text())
    assert owner['account_id'] == ('210987654321' if owner['stack'] == 'aws-build' else '123456789012')
    assert owner['stack_id'] == (root / 'reserved-stack').read_text()
    assert owner['deployment_id'] == params['DeploymentId']
    state = {'outputs': outputs, 'stack_name': owner['stack'], 'stack_id': owner['stack_id'], 'parameters': params,
             'instance_state': 'terminated'}
    (root / 'deleted-stack').unlink(missing_ok=True)
    (root / 'deleted-volume').unlink(missing_ok=True)
    (root / 'deleted-budget').unlink(missing_ok=True)
    state_path.write_text(json.dumps(state))
    (root / 'change-set.json').unlink(missing_ok=True)
    (root / 'update-change-set.json').unlink(missing_ok=True)
    if (root / 'slow-foundation').exists():
        (root / 'clock').write_text(str(clock + 301))
    reply({})
elif operation == 'create-image':
    reply({'ImageId': 'ami-cache'})
elif operation in ('deregister-image', 'delete-snapshot'):
    reply({})
elif operation == 'describe-snapshots':
    reply({'Snapshots': [{'SnapshotId': 'snap-cache'}]})
elif operation == 'describe-images' and '--filters' in args and '"tag:' in args[args.index('--filters') + 1]:
    owner_tag = json.loads(args[args.index('--filters') + 1])[0]['Name']
    if owner_tag == 'tag:cloud-claude-gate-image' and (root / 'state/gate-image/image.json').exists():
        reply({'Images': [{'ImageId': 'ami-gate', 'Name': 'legacy-gate',
                           'BlockDeviceMappings': [{'Ebs': {'SnapshotId': 'snap-gate'}}]}]})
    else:
        reply({'Images': []})
elif operation == 'describe-images' and ('ami-cache' in args or
        '--owners' in args and args[args.index('--owners') + 1] == 'self'):
    reply({'Images': [{'ImageId': 'ami-cache', 'Name': 'builder-cache', 'State': 'available',
                       'BlockDeviceMappings': [{'DeviceName': '/dev/xvda', 'Ebs': {'SnapshotId': 'snap-cache'}}]}]})
elif operation == 'describe-images':
    reply({'Images': [{'ImageId': 'ami-fixture', 'OwnerId': '123456789012', 'Architecture': 'x86_64',
                       'State': 'available', 'Name': 'nixos-26.05-x86_64', 'RootDeviceName': '/dev/xvda'}]})
elif operation == 'describe-subnets':
    reply({'Subnets': [{'VpcId': 'vpc-fixture', 'AvailabilityZone': 'us-east-1a'}]})
elif operation == 'create-tags':
    (root / 'volume-owner').write_text(args[args.index('--tags') + 1].split('Value=', 1)[1]); reply({})
elif operation == 'describe-volumes':
    if (root / 'deleted-volume').exists():
        print('InvalidVolume.NotFound', file=sys.stderr); sys.exit(1)
    reply({'Volumes': [{'AvailabilityZone': 'us-east-1a', 'Encrypted': True, 'State': 'available',
                        'VolumeId': args[args.index('--volume-ids') + 1], 'Attachments': [],
                        'Size': 500, 'VolumeType': 'gp3', 'Iops': 6000, 'Throughput': 500,
                        'Tags': [{'Key': 'Project', 'Value': 'fixture-build'},
                                 {'Key': 'DeploymentId', 'Value': (root / 'volume-owner').read_text() if (root / 'volume-owner').exists() else ''},
                                 {'Key': 'aws:cloudformation:stack-id', 'Value': (root / 'reserved-stack').read_text() if (root / 'reserved-stack').exists() else ''}]}]})
elif operation == 'delete-volume':
    (root / 'deleted-volume').touch(); reply({})
elif service == 'budgets' and operation == 'describe-budget':
    if (root / 'deleted-budget').exists():
        print('NotFoundException', file=sys.stderr); sys.exit(1)
    reply({'Budget': {'BudgetName': args[args.index('--budget-name') + 1]}})
elif service == 'budgets' and operation == 'delete-budget':
    (root / 'deleted-budget').touch(); reply({})
elif operation == 'describe-instances':
    if '--filters' in args:
        reply({'Reservations': []}); sys.exit(0)
    if (root / 'missing-instance').exists():
        print('InvalidInstanceID.NotFound: instance does not exist', file=sys.stderr)
        sys.exit(1)
    if os.environ.get('BOX_FIXTURE'):
        live_path = root / 'live.json'
        live = json.loads(live_path.read_text())
        live['observations'] = live.get('observations', 0) + 1
        if live['observations'] >= live.get('stop_after', 3): live['ec2'] = 'stopped'
        live_path.write_text(json.dumps(live))
        state['instance_state'] = live['ec2']
    reply({'Reservations': [{'Instances': [{'InstanceId': 'i-fixture', 'LaunchTime': 'fixture-boot',
                                            'State': {'Name': state.get('instance_state', 'stopped')}}]}]})
elif operation == 'stop-instances':
    assert args[args.index('--instance-ids') + 1] == state['outputs']['InstanceId']
    state['instance_state'] = 'stopped'
    state_path.write_text(json.dumps(state))
    if os.environ.get('BOX_FIXTURE'):
        live_path = root / 'live.json'
        live = json.loads(live_path.read_text())
        live.update(ec2='stopped', forced_stop=True)
        live_path.write_text(json.dumps(live))
    reply({'StoppingInstances': [{'InstanceId': 'i-fixture', 'CurrentState': {'Name': 'stopped'}}]})
elif operation == 'start-instances':
    assert args[args.index('--instance-ids') + 1] == state['outputs']['InstanceId']
    capacity = root / 'capacity-refusals'
    if capacity.exists() and int(capacity.read_text()) > 0:
        capacity.write_text(str(int(capacity.read_text()) - 1))
        print('InsufficientInstanceCapacity: no Spot capacity', file=sys.stderr)
        sys.exit(1)
    state['instance_state'] = 'pending'
    state_path.write_text(json.dumps(state))
    if os.environ.get('BOX_FIXTURE'):
        live_path = root / 'live.json'
        live = json.loads(live_path.read_text())
        live.update(ec2='running', observations=0)
        live_path.write_text(json.dumps(live))
    reply({'StartingInstances': [{'InstanceId': 'i-fixture', 'CurrentState': {'Name': 'pending'}}]})
elif operation == 'describe-spot-price-history':
    reply({'SpotPriceHistory': [{'Timestamp': datetime.datetime.fromtimestamp(clock, datetime.UTC).isoformat(),
                                 'SpotPrice': '0.1'}]})
elif operation == 'get-service-quota':
    reply({'Quota': {'Value': 128}})
elif operation == 'list-buckets':
    reply({'Buckets': []})
elif operation == 'delete-objects':
    (root / 'list-objects-v2.json').write_text('{}')
    reply({})
elif operation == 'delete-bucket':
    name = args[args.index('--bucket') + 1]
    buckets = root / 'list-buckets.json'
    current = json.loads(buckets.read_text())
    current['Buckets'] = [row for row in current['Buckets'] if row['Name'] != name]
    buckets.write_text(json.dumps(current))
    reply({})
elif operation == 'get-cost-and-usage':
    period = args[args.index('--time-period') + 1]
    assert all(len(part.split('=')[1]) == 10 for part in period.split(','))
    bounds = dict(part.split('=', 1) for part in period.split(','))
    first, end = (datetime.datetime.fromisoformat(bounds[key]) for key in ('Start', 'End'))
    days = []
    while first < end:
        following = first + datetime.timedelta(days=1)
        days.append({'TimePeriod': {'Start': first.date().isoformat(), 'End': following.date().isoformat()},
                     'Estimated': False, 'Total': {}, 'Groups': [{'Keys': ['USE2-SpotUsage:m7a.4xlarge'],
                         'Metrics': {'UnblendedCost': {'Amount': '0.1', 'Unit': 'USD'},
                                     'UsageQuantity': {'Amount': '1', 'Unit': 'Hrs'}}}]})
        first = following
    reply({'ResultsByTime': days})
else:
    raise AssertionError((service, operation))
'''


@lru_cache(maxsize=None)
def compile_fake(source: str) -> CodeType:
    return compile(source, '<deployment fake>', 'exec')


def run_fake(path: str, *, run_name: str = '__main__') -> dict[str, object]:
    namespace: dict[str, object] = {'__name__': run_name, '__file__': path}
    exec(compile_fake(Path(path).read_text()), namespace)
    return namespace


@contextmanager
def exact_environment(environment: Mapping[str, str]) -> Generator[None]:
    """Make os.environ equal to environment, then restore it. Only the keys that differ change."""
    previous = dict(os.environ)
    for key in previous.keys() - environment.keys():
        del os.environ[key]
    for key, value in environment.items():
        if previous.get(key) != value:
            os.environ[key] = value
    try:
        yield
    finally:
        for key in os.environ.keys() - previous.keys():
            del os.environ[key]
        for key, value in previous.items():
            if os.environ.get(key) != value:
                os.environ[key] = value


class FixtureExecutor:
    """Run Python fixture commands without starting another interpreter."""

    def __init__(self, root: Path) -> None:
        self.root: Path = root

    def run(self, arguments: Sequence[str], *, capture_output: bool, text: bool,
            timeout: float, check: bool, env: dict[str, str] | None = None,
            input: str | None = None) -> subprocess.CompletedProcess[str]:
        environment = dict(os.environ) if env is None else env
        found = shutil.which(arguments[0], path=environment.get('PATH'))
        path = Path(found) if found else Path(arguments[0])
        if (path.parent != self.root / 'bin' or not path.read_text().startswith(f'#!{sys.executable}\n')
                or input is not None):
            return subprocess.run(arguments, capture_output=capture_output, text=text, timeout=timeout,
                                  check=check, env=env, input=input)
        assert capture_output and text
        stdout, stderr = StringIO(), StringIO()
        status = 0
        with (exact_environment(environment),
              mock.patch.object(sys, 'argv', [str(path), *arguments[1:]]),
              mock.patch.object(runpy, 'run_path', side_effect=run_fake),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            try:
                _ = run_fake(str(path))
            except SystemExit as exit:
                if exit.code is None:
                    status = 0
                elif isinstance(exit.code, int):
                    status = exit.code
                else:
                    print(exit.code, file=sys.stderr)
                    status = 1
        result = subprocess.CompletedProcess(arguments, status, stdout.getvalue(), stderr.getvalue())
        if check:
            result.check_returncode()
        return result


class RegionalRetirementAws:
    """Keep CloudFormation status and storage counts for the retirement tests."""

    def __init__(self, regions: Sequence[str], fault: str) -> None:
        self.fault: str = fault
        self.calls: list[tuple[str, str]] = []
        self.deletes: list[str] = []
        self.waits: list[str] = []
        self.status: dict[str, str] = dict.fromkeys(regions, 'UPDATE_COMPLETE')

    @staticmethod
    def stack_id(region: str) -> str:
        return f'arn:aws:cloudformation:{region}:123456789012:stack/fixture-build-gates-{region}/fixture'

    def run(self, arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
        region_index = arguments.index('--region') + 1
        region, operation = arguments[region_index], arguments[region_index + 2]
        self.calls.append((region, operation))
        assert '--profile' not in arguments
        assert ledger.mapping(options['env'])['AWS_ACCESS_KEY_ID'] == 'fixture-admin-id'
        reply: dict[str, object]
        if operation == 'get-caller-identity':
            reply = {'Account': '999999999999' if self.fault == 'account' else '123456789012'}
        else:
            reply = self.regional_reply(region, operation, arguments)
        error = reply.get('failure', '')
        return subprocess.CompletedProcess(arguments, 254 if error else 0, json.dumps(reply), str(error))

    def regional_reply(self, region: str, operation: str, arguments: Sequence[str]) -> dict[str, object]:
        status = self.status[region]
        stack_id = self.stack_id(region)
        second = region == next(reversed(self.status))
        if operation == 'list-stacks':
            return {'StackSummaries': [{'StackName': f'fixture-build-gates-{region}', 'StackStatus': status,
                    'StackId': stack_id + '-new' if second and self.fault == 'replaced' else stack_id}]}
        if operation == 'get-template':
            resources = {'GateSecurityGroup': {'Type': 'AWS::EC2::SecurityGroup'}}
            if second and self.fault == 'template':
                resources['OtherBucket'] = {'Type': 'AWS::S3::Bucket'}
            if second and self.fault == 'template-text':
                return {'TemplateBody': 'Resources:\n  GateSecurityGroup:\n    Type: AWS::EC2::SecurityGroup\n'}
            return {'TemplateBody': {'Resources': resources}}
        if operation == 'list-stack-resources':
            summaries = [{'LogicalResourceId': 'GateSecurityGroup', 'ResourceType': 'AWS::EC2::SecurityGroup',
                          'PhysicalResourceId': 'sg-fixture-retired'}]
            if second and self.fault == 'resource':
                summaries.append({'LogicalResourceId': 'OtherBucket', 'ResourceType': 'AWS::S3::Bucket'})
            return {'StackResourceSummaries': summaries}
        if operation == 'describe-instances':
            return {'Reservations': [{'Instances': [{}]}] if second and self.fault == 'instance' else []}
        if operation == 'describe-spot-instance-requests':
            return {'SpotInstanceRequests': [{'State': 'open'}] if second and self.fault == 'spot' else []}
        if operation == 'describe-snapshots':
            if second and (self.fault == 'storage' or self.fault == 'after-storage' and status == 'DELETE_COMPLETE'):
                return {'failure': 'An error occurred (AccessDenied) when calling the DescribeSnapshots operation'}
            return {'Snapshots': [{'StorageTier': 'archive'}, {'StorageTier': 'standard'}]}
        if operation == 'describe-volumes':
            volumes = [{'VolumeType': 'gp3', 'Size': 24}]
            if second:
                volumes.extend([{'VolumeType': 'gp3', 'Size': 40}, {'VolumeType': 'io2', 'Size': 128}])
            return {'Volumes': volumes}
        if operation == 'describe-log-groups':
            return {'logGroups': [] if status == 'DELETE_COMPLETE' else [{'storedBytes': 123}]}
        if operation == 'list-buckets':
            return {'Buckets': [{'Name': 'private-fixture-bucket'}]}
        if operation == 'delete-stack':
            self.deletes.append(arguments[arguments.index('--stack-name') + 1])
            self.status[region] = 'DELETE_IN_PROGRESS'
            return {}
        if operation == 'wait':
            self.waits.append(arguments[arguments.index('--stack-name') + 1])
            if not (second and self.fault == 'unconfirmed'):
                self.status[region] = 'DELETE_COMPLETE'
            return {}
        raise AssertionError(f'Unexpected regional AWS operation: {operation}')


LEGACY_IMAGE_NAMES = frozenset(('gate-old', 'builder-old'))


LEGACY_FIXTURE_IMAGE_REMOVALS = frozenset(('gate-old', 'builder-old'))


class GateImageAws:
    """Keep the gate stack, the saved gate image and its snapshot in local test state."""
    def __init__(self, failure: str = '') -> None:
        self.failure: str = failure
        self.commands: list[list[str]] = []
        self.version: int = 1
        self.gate_changes: list[dict[str, object]] = []
        self.stack_events: list[dict[str, object]] = []
        self.image_parameter: str = 'ami-old'
        self.region_images: str = ''
        self.manifest: Path = Path()
        self.live_template: dict[str, object] = {'Resources': {
            'GateExpiryFunction': {'live': 'keep'}, 'GateScalerPolicy': {'Properties': {
                'PolicyDocument': {'Statement': [{'Effect': 'Allow', 'Action': ['ec2:RunInstances'],
                    'Resource': {'Fn::Sub': 'arn:${AWS::Partition}:ec2:${AWS::Region}::image/${GateImage}'}}]}}}}}
        self.images: dict[str, dict[str, object]] = {
            'ami-old': {'ImageId': 'ami-old', 'Name': 'gate-old', 'State': 'available', 'Tags': self.tags(),
                'BlockDeviceMappings': [{'DeviceName': '/dev/xvda', 'Ebs': {'SnapshotId': 'snap-old', 'VolumeSize': 32}}]},
            'ami-builder': {'ImageId': 'ami-builder', 'Name': 'builder-old',
                'Tags': [{'Key': box.IMAGE_OWNER_TAG, 'Value': 'true'}],
                'BlockDeviceMappings': [{'Ebs': {'SnapshotId': 'snap-builder'}}]}}
        self.snapshots: dict[str, dict[str, object]] = {
            'snap-old': {'SnapshotId': 'snap-old', 'Tags': self.tags()},
            'snap-builder': {'SnapshotId': 'snap-builder', 'Tags': [{'Key': box.IMAGE_OWNER_TAG, 'Value': 'true'}]}}

    @staticmethod
    def tags() -> list[dict[str, str]]:
        return [{'Key': gate_box.GATE_IMAGE_OWNER_TAG, 'Value': 'true'}]

    def __call__(self, arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
        args = list(arguments)
        self.commands.append(args)
        operation = args[args.index('--region') + 3]
        reply: dict[str, object] = {}
        error = ''
        if operation == 'get-cost-and-usage':
            reply = account_reply(arguments)
        elif operation == 'describe-stacks':
            parameters = [{'ParameterKey': 'GateImage', 'ParameterValue': self.image_parameter},
                          {'ParameterKey': 'VpcId', 'ParameterValue': 'vpc-fixture'}]
            if self.region_images:
                parameters.append({'ParameterKey': 'GateRegionImages', 'ParameterValue': self.region_images})
            reply = {'Stacks': [{'StackStatus': 'UPDATE_COMPLETE', 'StackId': 'fixture-stack',
                'Parameters': parameters,
                'Outputs': [{'OutputKey': 'GateLaunchVersion', 'OutputValue': str(self.version)}]}]}
        elif operation == 'get-template':
            reply = {'TemplateBody': self.live_template}
        elif operation == 'create-change-set':
            self.gate_changes.append({'Parameters': json.loads(args[args.index('--parameters') + 1]),
                'Template': json.loads(Path(args[args.index('--template-body') + 1].removeprefix('file://')).read_text())})
        elif operation == 'describe-change-set':
            reply = {'Status': 'CREATE_COMPLETE', 'Changes': [
                {'ResourceChange': {'LogicalResourceId': 'GateLaunchTemplate'}}]}
        elif operation == 'execute-change-set':
            if self.failure == 'activate':
                error = 'fixture activation failure'
            else:
                change = self.gate_changes[-1]
                self.live_template = ledger.mapping(change['Template'])
                for row in ledger.rows(change, 'Parameters'):
                    if row['ParameterKey'] == 'GateRegionImages' and 'ParameterValue' in row:
                        self.region_images = str(row['ParameterValue'])
                    if row['ParameterKey'] == 'GateImage' and 'ParameterValue' in row:
                        image = ledger.text(row, 'ParameterValue')
                        if image != self.image_parameter:
                            self.version += 1
                            self.image_parameter = image
        elif operation == 'wait':
            if 'stack-update-complete' in args and (self.failure == 'waiter'
                    or self.failure == 'narrow waiter' and len(self.gate_changes) == 2):
                error = 'fixture stack waiter failure'
        elif operation == 'describe-stack-events':
            reply = {'StackEvents': self.stack_events}
        elif operation == 'delete-change-set':
            pass
        elif operation == 'describe-images' and '--image-ids' in args:
            image = self.images.get(args[args.index('--image-ids') + 1])
            reply = {'Images': [image] if image else []}
        elif operation in ('describe-images', 'describe-snapshots'):
            owner = ledger.text(ledger.rows({'rows': cast(object, json.loads(args[args.index('--filters') + 1]))},
                                            'rows')[0], 'Name').removeprefix('tag:')
            tags = [{'Key': owner, 'Value': 'true'}]
            if operation == 'describe-images':
                reply = {'Images': [row for row in self.images.values() if row.get('Tags') == tags]}
            else:
                reply = {'Snapshots': [row for row in self.snapshots.values() if row['Tags'] == tags]}
        elif operation == 'deregister-image':
            del self.images[args[args.index('--image-id') + 1]]
        elif operation == 'delete-snapshot':
            del self.snapshots[args[args.index('--snapshot-id') + 1]]
        else:
            raise AssertionError(operation)
        if self.manifest.exists():
            record = remote.read_record(self.manifest)
            home = ledger.rows(record, 'regions')[0] if 'regions' in record else record
            selected = str(home.get('cpu_image', home.get('image')))
            if selected not in self.launchable_images():
                raise AssertionError(f'The selected image {selected} has no launch permission')
        return subprocess.CompletedProcess(args, int(bool(error)), json.dumps(reply), error)

    def launchable_images(self) -> set[str]:
        policy = ledger.mapping(ledger.mapping(ledger.mapping(
            ledger.mapping(self.live_template['Resources'])['GateScalerPolicy'])['Properties'])['PolicyDocument'])
        transition = [row for row in ledger.rows(policy, 'Statement') if row.get('Sid') == 'GateImageTransition']
        return {self.image_parameter, *(arn.split('/')[-1] for arn in self.region_images.split(',') if arn),
                *[ledger.text(ledger.mapping(row['Resource']), 'Fn::Sub').split('/')[-1]
                                      for row in transition]}


class CloudTrailExportTests(CostFixture):
    secret: Path = Path()
    summary: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.secret = self.root / 'admin.gpg'
        self.configure(
            f'admin_secret_file={self.secret}\ndeployment_profile=build-admin\n'
            + 'region=us-east-1\ndeployment_timeout_s=30\n')
        self.configure_gate('regions=us-west-2 us-west-2\n')
        _ = self.secret.write_bytes(b'encrypted fixture')
        self.secret.chmod(0o600)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            'AWS_SHARED_CREDENTIALS_FILE': str(self.root / 'credentials'),
            'BUILD_TARGETS_STATE_DIR': str(self.state),
        })))
        self.summary = self.state / 'aws' / 'cloudtrail' / 'summary.tsv'

    def test_cloudtrail_export_publishes_sorted_counts_after_all_pages(self) -> None:
        event = {'Username': 'alice', 'EventSource': 'ec2.amazonaws.com', 'EventName': 'DescribeInstances',
                 'CloudTrailEvent': 'private event body'}
        other = {**event, 'Username': 'bob', 'EventSource': 's3.amazonaws.com', 'EventName': 'GetObject'}
        calls: list[tuple[str, str]] = []
        fail = False

        def execute(arguments: Sequence[str], *, timeout: float, env: dict[str, str] | None = None,
                    **options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(options, {'capture_output': True, 'text': True, 'check': False})
            self.assertEqual(timeout, 30)
            assert env is not None
            self.assertEqual(env['AWS_ACCESS_KEY_ID'], 'fixture-admin-key')
            self.assertEqual(env['AWS_SECRET_ACCESS_KEY'], 'fixture-admin-secret')
            self.assertNotIn('--profile', arguments)
            self.assertEqual(arguments[3:5], ['cloudtrail', 'lookup-events'])
            self.assertIn('--no-paginate', arguments)
            self.assertEqual(arguments[arguments.index('--max-results') + 1], '50')
            self.assertEqual(arguments[arguments.index('--start-time') + 1], '2026-08-01T12:00:00+00:00')
            self.assertEqual(arguments[arguments.index('--end-time') + 1], '2026-10-30T12:00:00+00:00')
            region = arguments[arguments.index('--region') + 1]
            cursor = arguments[arguments.index('--next-token') + 1] if '--next-token' in arguments else ''
            calls.append((region, cursor))
            if region == 'us-west-2':
                reply = {'Events': [event]} if cursor else {'Events': [other, event], 'NextToken': 'page-two'}
            elif fail:
                return subprocess.CompletedProcess(arguments, 1, '',
                                                   'LookupEvents denied for 123456789012 with fixture-admin-secret')
            else:
                reply = {'Events': [event, {**other, 'Username': None}]}
            return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

        expected = (
            'region\tusername\tevent source\tevent name\tcount\n'
            + 'us-east-1\t\ts3.amazonaws.com\tGetObject\t1\n'
            + 'us-east-1\talice\tec2.amazonaws.com\tDescribeInstances\t1\n'
            + 'us-west-2\talice\tec2.amazonaws.com\tDescribeInstances\t2\n'
            + 'us-west-2\tbob\ts3.amazonaws.com\tGetObject\t1\n')
        credentials = json.dumps({
            'aws_access_key_id': 'fixture-admin-key', 'aws_secret_access_key': 'fixture-admin-secret',
            'tailscale_client_id': 'fixture-client', 'tailscale_client_secret': 'fixture-oauth-secret',
        }).encode()
        self.summary.parent.mkdir(parents=True, mode=0o755)
        _ = self.summary.write_text('previous complete summary\n')
        self.summary.chmod(0o644)
        for fail in (False, True):
            with self.subTest(fail=fail):
                subject = deploy.Deployment(self.settings, self.summary.parent.parent, self.root, execute=execute,
                                            clock=lambda: datetime(2026, 10, 30, 12, tzinfo=UTC).timestamp())
                calls.clear()
                with (mock.patch.object(deploy, 'Deployment', return_value=subject),
                      mock.patch.object(sys, 'argv', ['deploy.py', 'cloudtrail-export', '--settings', str(self.settings)]),
                      mock.patch.object(admin_secrets, 'read_hidden', return_value='fixture passphrase') as read_hidden,
                      mock.patch.object(admin_secrets, 'crypt', return_value=credentials),
                      redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors):
                    self.assertEqual(deploy.main(), int(fail))
                read_hidden.assert_called_once_with('Admin passphrase: ')
                self.assertEqual(calls, [('us-west-2', ''), ('us-west-2', 'page-two'), ('us-east-1', '')])
                progress = ['us-west-2 pages=2 events=3']
                if not fail:
                    progress += ['us-east-1 pages=1 events=2', f'{self.summary}: 3 distinct (username, source, name) rows']
                self.assertEqual(output.getvalue().splitlines(), progress)
                self.assertEqual(errors.getvalue(),
                    'aws_deploy: us-east-1: LookupEvents denied for [redacted] with [redacted]\n' if fail else '')
                self.assertEqual(self.summary.read_text(), expected)
                self.assertEqual(self.summary.stat().st_mode & 0o777, 0o600)
                self.assertEqual(self.summary.parent.stat().st_mode & 0o777, 0o700)

    def test_cloudtrail_dry_run_checks_file_and_terminal_without_unlocking(self) -> None:
        subject = deploy.Deployment(self.settings, self.summary.parent.parent, self.root,
                                    clock=lambda: datetime(2026, 10, 30, 12, tzinfo=UTC).timestamp())
        for mode, terminal_available, reason in (
            (0o600, True, ''),
            (0o644, True, 'require an encrypted file, mode 0600'),
            (0o600, False, 'no /dev/tty is available'),
        ):
            with self.subTest(mode=mode, terminal_available=terminal_available):
                self.secret.chmod(mode)

                def terminal() -> int:
                    if not terminal_available:
                        raise admin_secrets.SecretsRefused('run deploy.py in a terminal; no /dev/tty is available')
                    return os.open(os.devnull, os.O_RDWR)

                with (mock.patch.object(deploy, 'Deployment', return_value=subject),
                      mock.patch.object(sys, 'argv',
                                        ['deploy.py', 'cloudtrail-export', '--dry-run', '--settings', str(self.settings)]),
                      mock.patch.object(admin_secrets, 'terminal', side_effect=terminal) as open_terminal,
                      mock.patch.object(admin_secrets, 'read_hidden', side_effect=AssertionError('Unexpected prompt')) as prompt,
                      mock.patch.object(admin_secrets, 'crypt', side_effect=AssertionError('Unexpected decryption')) as crypt,
                      mock.patch.object(subject, 'execute', side_effect=AssertionError('Unexpected AWS call')) as execute,
                      redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors):
                    self.assertEqual(deploy.main(), int(bool(reason)))
                prompt.assert_not_called()
                crypt.assert_not_called()
                execute.assert_not_called()
                self.assertEqual(open_terminal.call_count, int(mode == 0o600))
                self.assertFalse(self.summary.parent.exists())
                if reason:
                    self.assertIn(reason, errors.getvalue())
                    self.assertEqual(output.getvalue(), '')
                    continue
                self.assertEqual(errors.getvalue(), '')
                regions, window, path, *commands = output.getvalue().splitlines()
                self.assertEqual(regions, 'Regions: us-west-2, us-east-1')
                self.assertEqual(window, 'UTC window: 2026-08-01T12:00:00+00:00 to 2026-10-30T12:00:00+00:00')
                self.assertEqual(path, f'Summary path: {self.summary}')
                self.assertEqual(len(commands), 2)
                for command, region in zip(commands, ('us-west-2', 'us-east-1'), strict=True):
                    arguments = shlex.split(command)
                    self.assertEqual(arguments[:5], ['aws', '--region', region, 'cloudtrail', 'lookup-events'])
                    self.assertNotIn('--profile', arguments)
                    self.assertNotIn('--next-token', arguments)


class PublicCloneTests(CostFixture):
    def run_command(self) -> tuple[int, str, str]:
        argv = ['deploy.py', 'use-public-clone', '--directory', str(self.state)]
        with (mock.patch.object(sys, 'argv', argv),
              mock.patch.object(admin_secrets, 'credentials_file', side_effect=AssertionError('admin credentials')),
              mock.patch.object(admin_secrets, 'read_hidden', side_effect=AssertionError('passphrase prompt')),
              mock.patch.object(deploy.Deployment, '_api', side_effect=AssertionError('AWS call')),
              redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors):
            status = deploy.main()
        return status, output.getvalue(), errors.getvalue()

    def test_use_public_clone_without_credentials(self) -> None:
        path = self.state / 'gate-deployment.json'
        saved: dict[str, object] = {'deployment_id': 'fixture', 'regions': [{'region': 'us-east-2'}]}
        cloud_gate.save(path, {**saved, 'source_tool_paths': ['/nix/store/' + 'a' * 32 + '-tool']})
        self.assertEqual(self.run_command(), (0, 'Gates now use the public clone. The next gate takes the public clone.\n', ''))
        manifest = remote.read_record(path)
        self.assertEqual(manifest, saved)
        self.assertIs(gate_source.deployment_source(manifest), gate_source.PUBLIC_CLONE_SOURCE)
        with mock.patch.object(cloud_gate, 'save') as save:
            self.assertEqual(self.run_command(), (0, 'Gates already use the public clone.\n', ''))
            save.assert_not_called()

    def test_use_public_clone_busy_lock(self) -> None:
        path = self.state / 'gate-deployment.json'
        cloud_gate.save(path, {'source_tool_paths': ['fixture']})
        before = path.read_bytes()
        with account_stack_lock(self.state, shared=True) as access:
            self.assertIs(access, file_lock.LockResult.ACQUIRED)
            self.assertEqual(self.run_command(), (1, '', 'aws_deploy: use-public-clone: Gate launches hold the AWS account lock. Try again in a minute.\n'))
        self.assertEqual(path.read_bytes(), before)

    def test_use_public_clone_missing_deployment(self) -> None:
        self.assertEqual(self.run_command(), (1, '', 'use-public-clone: no gate deployment\n'))


class DeploymentTests(CostFixture):
    now: int = 0
    bundle: Path = Path()
    credentials: Path = Path()
    notification_file: Path = Path()
    price_file: Path = Path()
    gate_admin_api: aws_target.AwsCli | None = None
    patch_sections: ClassVar[dict[str, str]] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = cast(object, self.enterContext(mock.patch.object(box, 'urlopen', side_effect=AssertionError('tests require a fake tailnet transport'))))
        _ = write_config_fixture(self.root / 'build_folders.conf')
        write_private_build_roots(self.root / 'build_folders.conf', self.root / 'build')
        self.now = int(datetime.fromisoformat(DAY + "T23:59:00+00:00").timestamp())
        self.bundle = self.root / 'bundle'
        self.bundle.mkdir()
        bootstrap = self.bundle / 'bootstrap.sh'
        _ = bootstrap.write_text('#!/usr/bin/env bash\ntrue\n')
        hosts = self.root / 'nixos/hosts'
        hosts.mkdir(parents=True)
        modules = hosts.parent / 'modules/linux'
        modules.mkdir(parents=True)
        _ = (modules / 'tailscale.nix').write_text(
            '# The module enables Tailscale SSH.\n{ services.tailscale = {\n' +
            '  enable = true;\n  extraSetFlags = [ "--ssh" ];\n  openFirewall = true;\n}; }\n')
        _ = (hosts / 'aws-build-base.nix').write_text(
            '# The base shares the transport module.\n{ ... }: { imports = [ ../modules/linux/tailscale.nix ]; }')
        self.notification_file = self.root / 'notification-email'
        _ = self.notification_file.write_text('build@example.invalid\n')
        self.text_setting('notification_email_file', str(self.notification_file))
        self.price_file = self.root / 'deployment-price'
        values = {
            'admin_secret_file': str(self.root / 'admin.gpg'), 'deployment_profile': 'build-admin', 'stack_name': 'fixture-build',
            'ami_id': 'ami-fixture', 'ami_owner_id': '123456789012', 'nixos_release': '26.05',
            'availability_zone': 'us-east-1a', 'vpc_id': 'vpc-fixture', 'subnet_id': 'subnet-fixture',
            'root_device_name': '/dev/xvda', 'scaler_user_name': 'build-scaler',
        }
        values.update({
            'spot_max_usd_per_hour': '0.5',
            'budget_notice_low_percent': '50', 'budget_notice_high_percent': '80', 'budget_stop_percent': '100',
            'deployment_timeout_s': '30', 'preflight_max_age_s': '300', 'fixed_usd_per_month': '0.001',
            'retained_storage_usd_per_month': '0', 'root_storage_usd_per_month': '0',
            'ipv4_usd_per_month': '0', 'gp3_iops_usd_per_month': '0', 'gp3_throughput_usd_per_month': '0',
            'region': 'us-east-1', 'cost_explorer_lookback_days': '1',
            'cost_explorer_tag_key': 'Project', 'cost_explorer_tag_value': 'fixture-build', 'accounting_zone': 'UTC',
        })
        for key, value in values.items():
            self.replace(key, value)
        gates = self.root / 'cloud_gate.conf'
        self.configure_gate(
            "regions=us-east-1\nroot_gib=40\nshared_usd_per_month=1\n")
        # Quota cases assume these targets; pin them in place so a /tune of the shipped values never breaks a test.
        _ = gates.write_text(re.sub(r'^(gpu_spot_quota_request_vcpus)=.*$', r'\1=4',
                                    re.sub(r'^(spot_quota_request_vcpus)=.*$', r'\1=128', gates.read_text(), flags=re.M), flags=re.M))
        _ = cast(object, self.enterContext(mock.patch.object(admin_secrets.AdminSecretSession, 'get', return_value=
            admin_secrets.AdminCredentials('fixture-admin-id', 'fixture-admin-secret', 'fixture-client', 'fixture-oauth-secret'))))
        self.credentials = self.root / 'credentials'
        _ = self.credentials.write_text('')
        self.credentials.chmod(0o600)
        bin_path = self.root / 'bin'
        bin_path.mkdir()
        self.fake_commands(f'#!{sys.executable}\n' + FAKE_AWS, 'aws')
        status = {'Self': {'HostName': 'natedev', 'DNSName': 'natedev.tail21e383.ts.net.', 'TailscaleIPs': ['100.64.0.1']},
                  'Peer': {'mac': {'HostName': "Nate's MacBook Pro 2023", 'DNSName': 'nates-macbook-pro-2023.tail21e383.ts.net.', 'TailscaleIPs': ['100.64.0.2']}}}
        self.fake_commands(f'#!{sys.executable}\nprint({json.dumps(status)!r})\n', 'tailscale')
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            'PATH': f'{bin_path}{os.pathsep}{os.environ["PATH"]}', 'DEPLOY_FIXTURE': str(self.root),
            'AWS_SHARED_CREDENTIALS_FILE': str(self.credentials),
            'BOX_REAL_GIT': shutil.which('git') or 'git',
        })))
        _ = cast(object, self.enterContext(mock.patch.object(target_config, 'ssh_target_state_directory', return_value=self.state)))
        self.set_clock(self.now)
        if self._testMethodName not in self.process_tests:
            process = SimpleNamespace(**{**cast(Mapping[str, object], vars(subprocess)), 'run': FixtureExecutor(self.root).run})
            _ = self.enterContext(mock.patch.object(aws_cli, 'subprocess', process))

    # These tests retain child processes for environment, timeout, exit, and redaction checks.
    process_tests: ClassVar[frozenset[str]] = frozenset({
        'test_price_command_writes_private_state_for_the_selected_zone_and_admin_environment',
        'test_compute_timeout_keeps_exact_instance_costs_until_preparation_recovers',
        'test_terminal_update_failure_reconciles_compute_but_uncertain_failure_keeps_it_pending',
        'test_failure_redacts_the_prepared_address_after_the_private_file_changes',
        'test_update_failure_reports_current_events_and_rollback_without_the_address',
        'test_create_reservation_failures_report_events_reason_status_and_redact',
        'test_unconfirmed_scaler_key_is_deleted_and_never_printed',
        'test_admin_child_receives_only_the_environment_credentials',
        'test_admin_child_timeout_and_error_redact_secrets',
    })

    def test_admin_child_receives_only_the_environment_credentials(self) -> None:
        source = '''import json, os, sys
print(json.dumps({'key': os.environ.get('AWS_ACCESS_KEY_ID') == 'fixture-admin-id',
                  'secret': os.environ.get('AWS_SECRET_ACCESS_KEY') == 'fixture-admin-secret',
                  'config': os.environ.get('AWS_CONFIG_FILE'), 'profile': '--profile' in sys.argv,
                  'inherited_profile': 'AWS_PROFILE' in os.environ}))
'''
        self.fake_commands(f'#!{sys.executable}\n' + source, 'aws')
        execute = admin_secrets.AdminSecretSession(self.settings).executor(aws_target.execute_command)
        with mock.patch.dict(os.environ, {'AWS_PROFILE': 'unrelated'}):
            result = execute(['aws', '--profile', 'build-admin'], capture_output=True, text=True,
                             timeout=TEST_HANG_GUARD_SECS, check=True)
        self.assertEqual(json.loads(result.stdout), {'key': True, 'secret': True, 'config': '/dev/null',
                                                    'profile': False, 'inherited_profile': False})
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, '')

    def test_admin_child_timeout_and_error_redact_secrets(self) -> None:
        session = admin_secrets.AdminSecretSession(self.settings)
        session.credentials = session.get()
        execute = session.executor(aws_target.execute_command)
        self.fake_commands(f'#!{sys.executable}\nimport time\ntime.sleep(5)\n', 'aws')
        with self.assertRaises(subprocess.TimeoutExpired) as timeout:
            _ = execute(['aws'], capture_output=True, text=True, timeout=0.02, check=False)
        self.assertEqual(cast(object, timeout.exception.cmd), 'administrator AWS command')
        self.assertIsNone(cast(object, timeout.exception.output))
        source = '''import os, sys
print(os.environ['AWS_ACCESS_KEY_ID'])
print('child refused ' + os.environ['AWS_SECRET_ACCESS_KEY'], file=sys.stderr)
sys.exit(7)
'''
        self.fake_commands(f'#!{sys.executable}\n' + source, 'aws')
        result = execute(['aws'], capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (7, '', 'child refused [redacted]\n'))
        with self.assertRaises(subprocess.CalledProcessError) as failure:
            _ = execute(['aws'], capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=True)
        self.assertEqual(failure.exception.returncode, 7)
        self.assertEqual(cast(object, failure.exception.stderr), 'child refused [redacted]\n')
        self.assertIsNone(cast(object, failure.exception.output))

    def test_fixture_executor_preserves_command_records_output_and_environment(self) -> None:
        runner = FixtureExecutor(self.root)
        environment = dict(os.environ, FIXTURE_CHILD_ONLY='present')
        arguments = ['aws', '--region', 'us-east-1', 'sts', 'get-caller-identity']
        real = subprocess.run(arguments, capture_output=True, text=True, env=environment,
                              check=False, timeout=TEST_HANG_GUARD_SECS)
        record = (self.root / 'commands.jsonl').read_bytes()
        (self.root / 'commands.jsonl').unlink()
        argv = sys.argv
        before = dict(os.environ)
        result = runner.run(arguments, capture_output=True, text=True, env=environment,
                            check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (real.returncode, real.stdout, real.stderr))
        self.assertEqual((self.root / 'commands.jsonl').read_bytes(), record)
        self.assertEqual(dict(os.environ), before)
        self.assertIs(sys.argv, argv)
        self.fake_commands(f'#!{sys.executable}\nimport sys\nprint("failure", file=sys.stderr)\nsys.exit(3)\n', 'aws')
        with self.assertRaises(subprocess.CalledProcessError) as failure:
            _ = runner.run(['aws'], capture_output=True, text=True, env=environment,
                           check=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(failure.exception.returncode, 3)
        self.assertEqual(cast(object, failure.exception.stderr), 'failure\n')
        self.assertEqual(dict(os.environ), before)
        self.assertIs(sys.argv, argv)

    @override
    def replace(self, key: str, value: str) -> None:
        if key in ('instance_id', 'existing_data_volume_id'):
            saved: dict[str, object] = aws_config.deployment_record(self.state)
            if not saved:
                saved = {'stack': 'previous-build', 'region': 'us-east-1',
                         'outputs': {'InstanceId': 'i-fixture'}}
            outputs = ledger.mapping(saved.get('outputs'))
            if key == 'instance_id':
                outputs['InstanceId'] = value
            else:
                outputs['ExistingDataInput'] = value
                outputs['DataVolumeId'] = value
            saved['outputs'] = outputs
            _ = (self.state / 'deployment.json').write_text(json.dumps(saved))
            return
        super().replace(key, value)

    def set_clock(self, at: int) -> None:
        self.now = at
        _ = (self.root / 'clock').write_text(str(at))


    def deployment(self) -> deploy.Deployment:
        return deploy.Deployment(self.settings, self.state, self.bundle, clock=lambda: self.now,
                                 notify=lambda _event: True)

    def previous_output(self, output: str, command: str) -> str:
        pending: list[str] = []
        previous: list[str] = []
        for line in output.splitlines():
            if not line.startswith(command + ': ') or line.startswith((command + ': refused:', command + ': image kept:')):
                previous.append(line)
                continue
            message = line.removeprefix(command + ': ')
            done = re.fullmatch(r'(.+) done in (\d+) s', message)
            heartbeat = re.fullmatch(r'still (.+), (\d+) min', message)
            if done:
                self.assertTrue(pending, line)
                self.assertEqual(pending.pop(), done[1])
            elif heartbeat:
                self.assertIn(heartbeat[1], pending)
            else:
                pending.append(message.removesuffix(' (can take several minutes)'))
        self.assertEqual(pending, [])
        return ''.join(line + '\n' for line in previous)

    def test_deployment_step_prints_start_and_elapsed_time(self) -> None:
        output = StringIO()
        with redirect_stdout(output), mock.patch.object(time, 'monotonic', side_effect=[10.0, 12.0]):
            with deploy.step('up', 'updating the stack', self.settings, hint='can take several minutes'):
                pass
        self.assertEqual(output.getvalue().splitlines(), [
            'up: updating the stack (can take several minutes)',
            'up: updating the stack done in 2 s'])

    def test_deployment_step_reports_failure_and_reraises(self) -> None:
        output = StringIO()
        with redirect_stdout(output), mock.patch.object(time, 'monotonic', side_effect=[10.0, 12.0]):
            with self.assertRaises(KeyboardInterrupt):
                with deploy.step('up', 'updating the stack', self.settings):
                    raise KeyboardInterrupt
        self.assertEqual(output.getvalue().splitlines(), [
            'up: updating the stack',
            'up: updating the stack failed after 2 s'])

    def test_deployment_step_prints_heartbeat_until_completion(self) -> None:
        self.replace('deploy_progress_interval_s', '0.001')
        heartbeat = threading.Event()

        class ProgressOutput(StringIO):
            @override
            def write(self, text: str) -> int:
                count = super().write(text)
                if 'up: still updating the stack,' in text:
                    heartbeat.set()
                return count

        output = ProgressOutput()
        with redirect_stdout(output):
            with deploy.step('up', 'updating the stack', self.settings, hint='can take several minutes'):
                self.assertTrue(heartbeat.wait(TEST_HANG_GUARD_SECS))
        self.assertRegex(output.getvalue(), r'up: still updating the stack, \d+ min\n')
        self.assertEqual(output.getvalue().splitlines()[0],
                         'up: updating the stack (can take several minutes)')
        self.assertRegex(output.getvalue().splitlines()[-1], r'^up: updating the stack done in \d+ s$')
        self.assertEqual(self.previous_output(output.getvalue(), 'up'), '')
        self.assertFalse(any(worker.name == 'deployment-progress' for worker in threading.enumerate()))

    def test_scaler_key_cleans_stale_and_unconfirmed_keys(self) -> None:
        subject = self.deployment()
        checkpoint = self.state / 'scaler-key.json'
        old_key = 'FIXTUREOLDKEY0000000'
        _ = checkpoint.write_text(json.dumps({'access_key_id': old_key}))
        with mock.patch.object(subject, '_scaler_present', return_value=False), \
                mock.patch.object(time, 'sleep', return_value=None):
            with self.assertRaisesRegex(deploy.DeploymentRefused, 'the new key was removed'):
                subject.scaler_key()
        deletes = [cast(list[str], row['args']) for row in self.commands('delete-access-key')]
        removed = [words[words.index('--access-key-id') + 1] for words in deletes]
        self.assertEqual(len(removed), 2)
        self.assertEqual(removed[0], old_key)
        self.assertNotEqual(removed[1], old_key)
        self.assertFalse(checkpoint.exists())
        self.assertEqual(self.credentials.read_text(), '')

    def test_stack_wait_uses_its_own_timeout_through_the_admin_executor(self) -> None:
        self.replace('stack_wait_timeout_s', '3600')
        calls: list[tuple[tuple[str, ...], float]] = []

        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool,
                    timeout: float, check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            calls.append((tuple(arguments), timeout))
            return aws_target.execute_command(arguments, capture_output=capture_output, text=text,
                                              timeout=timeout, check=check, env=env)

        subject = deploy.Deployment(self.settings, self.state, self.bundle, execute=execute,
                                    clock=lambda: self.now, notify=lambda _event: True)
        _ = subject.prepare()
        _ = subject.apply(approve_resources=True)
        waits = [(arguments, timeout) for arguments, timeout in calls if 'cloudformation' in arguments and 'wait' in arguments]
        self.assertTrue(waits)
        self.assertEqual({timeout for _, timeout in waits}, {3600})
        ordinary = [(arguments, timeout) for arguments, timeout in calls if 'wait' not in arguments]
        self.assertTrue(ordinary)
        self.assertEqual({timeout for _, timeout in ordinary}, {30})

    def test_secrets_command_prints_progress_without_exposing_credentials(self) -> None:
        arguments = ['deploy.py', 'secrets', '--settings', str(self.settings), '--directory', str(self.state),
                     '--output', str(self.bundle)]
        with (mock.patch.object(sys, 'argv', arguments), mock.patch.object(admin_secrets, 'configure') as configure,
              redirect_stdout(StringIO()) as output):
            self.assertEqual(deploy.main(), 0)
        configure.assert_called_once_with(self.settings)
        self.assertEqual(output.getvalue().splitlines()[0], 'secrets: saving encrypted credentials')
        self.assertEqual(self.previous_output(output.getvalue(), 'secrets'), '')

    def test_aws_trial_command_prints_progress_around_the_trial(self) -> None:
        arguments = ['deploy.py', 'aws-trial', '--base', 'base', '--changed', 'changed', '--modules', 'fixture/test_ok.py']
        with (mock.patch.object(sys, 'argv', arguments), mock.patch.object(aws_trial, 'main', return_value=0) as trial,
              redirect_stdout(StringIO()) as output):
            self.assertEqual(deploy.main(), 0)
        trial.assert_called_once_with(arguments[2:], conf.path('aws_target'), self.state)
        self.assertEqual(output.getvalue().splitlines()[0], 'aws-trial: running the trial')
        self.assertEqual(self.previous_output(output.getvalue(), 'aws-trial'), '')

    def commands(self, operation: str = '') -> list[dict[str, object]]:
        path = self.root / 'commands.jsonl'
        rows = [cast(dict[str, object], json.loads(line)) for line in path.read_text().splitlines()] if path.exists() else []
        if operation == 'deploy':
            # Compare parameters for both foundation deploys and inspected update executions.
            updates: dict[str, list[str]] = {}
            result: list[dict[str, object]] = []
            for row in rows:
                args = cast(list[str], row['args'])
                if 'create-change-set' in args and 'UPDATE' in args:
                    values = ledger.rows({'values': cast(object, json.loads(args[args.index('--parameters') + 1]))}, 'values')
                    updates[args[args.index('--change-set-name') + 1]] = [
                        f"{ledger.text(value, 'ParameterKey')}={value['ParameterValue']}"
                        for value in values if 'ParameterValue' in value]
                if 'deploy' in args:
                    result.append(row)
                elif 'execute-change-set' in args:
                    result.append({**row, 'args': [*args, *updates[args[args.index('--change-set-name') + 1]]]})
            return result
        return [row for row in rows if not operation or operation in cast(list[str], row['args'])]


    def failing_compute(self, failure: str) -> deploy.Deployment:
        compute_returned = False

        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool,
                    timeout: float, check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            nonlocal compute_returned
            operation = arguments[arguments.index('--region') + 3]
            if compute_returned and ((failure in ('stack', 'timeout') and operation == 'describe-stacks')
                                     or (failure == 'instance' and operation == 'describe-instances')):
                return subprocess.CompletedProcess(arguments, 1, '', 'the requested observation is unavailable')
            result = aws_target.execute_command(arguments, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)
            if operation == 'execute-change-set':
                compute_returned = True
                if failure == 'timeout':
                    raise subprocess.TimeoutExpired(arguments, timeout)
            return result

        return deploy.Deployment(self.settings, self.state, self.bundle, execute=execute,
                                 clock=lambda: self.now, notify=lambda _event: True)

    def instance_intervals(self, at: int) -> list[tuple[int, int, Decimal, int]]:
        costs = ledger.costs_from_evidence(ledger.CostLedger(self.state).read_snapshot(),
                                           aws_config.read_settings(self.settings), at, current_window=False)
        return [(r.start, r.end, r.usd, r.confirmed_uptime_s) for r in costs.intervals if r.kind == 'instance']


    def update_fixture(self) -> deploy.Deployment:
        subject = self.deployment()
        _ = subject.prepare()
        _ = subject.apply(approve_resources=True)
        self.set_clock(self.now + 1)
        _ = subject.prepare()
        return subject

    def gate_image_fixture(self, failure: str = '', *,
                           image_removal: frozenset[str] = LEGACY_IMAGE_NAMES
                           ) -> tuple[deploy.Deployment, GateImageAws]:
        subject = self.deployment()
        subject.image_removal = teardown.ImageRemovalList(image_removal)
        subject.directory = self.state / ('image-' + (failure or 'success'))
        subject.directory.mkdir()
        book = ledger.CostLedger(subject.directory)
        book.record_inventory(ledger.ResourceInventory(self.now - 1,
            (ledger.PricedResource('gate-shared', aws_config.money('1')),
             ledger.PricedResource('gate-image', aws_config.money('1.60'))), 'fixture', builder_removed=True))
        _ = (subject.directory / 'deployment.json').write_text(json.dumps({
            'stack_id': 'fixture-stack', 'stack': 'fixture-build'}))
        _ = (subject.directory / 'gate-deployment.json').write_text(json.dumps({
            'deployment_id': 'fixture', 'bucket': 'fixture-bucket', 'template': 'fixture-template',
            'version': '1', 'security_group': 'fixture-group', 'revision': 'f' * 40, 'image': 'ami-old',
            'subnets': [{'id': 'fixture-subnet', 'zone': 'fixture-zone'}]}))
        (subject.directory / 'gate-image').mkdir()
        _ = (subject.directory / 'gate-image/image.json').write_text('{"image_id":"ami-old"}')
        _ = (subject.directory / 'image.json').write_text('{"image_id":"ami-builder"}')
        fake = GateImageAws(failure)
        fake.manifest = subject.directory / 'gate-deployment.json'
        _ = self.enterContext(mock.patch.object(subject, '_api', return_value=aws_target.AwsCli(
            'fixture-admin', 'us-east-1', 1, execute=fake)))
        return subject, fake

    def run_hana_snapshot_removal(self, *, approve: bool = False, used: bool = False,
                                  first_id: str | None = teardown.OLD_HANA_SNAPSHOTS[0]
                                  ) -> tuple[int, str, str, list[tuple[str, ...]]]:
        first, second = teardown.OLD_HANA_SNAPSHOTS
        snapshots = [{'SnapshotId': second, 'VolumeSize': 300, 'StartTime': '2026-11-25T08:00:00Z'}]
        if first_id is not None:
            snapshots.append({'SnapshotId': first_id, 'VolumeSize': 40, 'StartTime': '2026-11-20T08:00:00Z'})
        images = [{'ImageId': 'ami-disabled', 'State': 'disabled',
                   'BlockDeviceMappings': [{'Ebs': {'SnapshotId': second}}]}] if used else []
        calls: list[tuple[str, ...]] = []

        def run(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(tuple(arguments[:4]), ('aws', '--region', 'us-east-2', 'ec2'))
            environment = cast(dict[str, str], options['env'])
            self.assertEqual(environment['AWS_ACCESS_KEY_ID'], 'fixture-admin-id')
            self.assertEqual(tuple(arguments[-4:]), ('--output', 'json', '--cli-error-format', 'legacy'))
            operation = tuple(arguments[4:-4])
            calls.append(operation)
            reply: dict[str, object]
            if operation[0] == 'describe-snapshots':
                self.assertEqual(operation[1:], ('--owner-ids', 'self', '--filters',
                    'Name=snapshot-id,Values=' + first + ',' + second))
                reply = {'Snapshots': snapshots}
            elif operation[0] == 'describe-images':
                self.assertEqual(operation[1:], ('--include-deprecated', '--include-disabled', '--filters',
                    'Name=block-device-mapping.snapshot-id,Values=' + first + ',' + second))
                reply = {'Images': images}
            elif operation[0] == 'delete-snapshot':
                reply = {}
            else:
                raise AssertionError(operation)
            return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

        process = SimpleNamespace(**{**cast(Mapping[str, object], vars(subprocess)), 'run': run})
        argv = ['deploy.py', 'remove-hana-snapshots', '--settings', str(self.settings)]
        if approve:
            argv.append('--approve-destroy')
        with (mock.patch.object(aws_cli, 'subprocess', process), mock.patch.object(sys, 'argv', argv),
              redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors):
            status = deploy.main()
        return status, output.getvalue(), errors.getvalue(), calls

    def test_remove_hana_snapshots_lists_sizes_dates_and_images(self) -> None:
        first, second = teardown.OLD_HANA_SNAPSHOTS
        status, output, errors, calls = self.run_hana_snapshot_removal(used=True)
        self.assertEqual(status, 0, errors)
        self.assertEqual(output.splitlines(), ['Old Hana snapshots in us-east-2',
            f'{first}  40 GiB  2026-11-20T08:00:00Z  Images none',
            f'{second}  300 GiB  2026-11-25T08:00:00Z  Images ami-disabled'])
        self.assertEqual([call[0] for call in calls], ['describe-snapshots', 'describe-images'])

    def test_remove_hana_snapshots_checks_both_before_deletion(self) -> None:
        status, output, errors, calls = self.run_hana_snapshot_removal(approve=True)
        self.assertEqual(status, 0, errors)
        self.assertEqual([call[0] for call in calls[:2]], ['describe-snapshots', 'describe-images'])
        self.assertEqual(calls[2:], [('delete-snapshot', '--snapshot-id', snapshot)
                                     for snapshot in teardown.OLD_HANA_SNAPSHOTS])
        self.assertEqual(output.count('deletion complete'), 2)

    def test_remove_hana_snapshots_deletes_while_a_gate_holds_the_lock(self) -> None:
        with (account_stack_lock(self.state, shared=True) as access,
              mock.patch('scripts.aws_target.deploy.account_stack_lock') as stack_lock):
            self.assertIs(access, file_lock.LockResult.ACQUIRED)
            status, output, errors, calls = self.run_hana_snapshot_removal(approve=True)
        self.assertEqual(status, 0, errors)
        self.assertEqual(output.count('deletion complete'), 2)
        self.assertEqual([call[0] for call in calls],
                         ['describe-snapshots', 'describe-images', 'delete-snapshot', 'delete-snapshot'])
        stack_lock.assert_not_called()

    def test_busy_stack_lock_refuses_approved_commands_before_credentials(self) -> None:
        self.replace('region', 'us-east-2')
        self.replace('availability_zone', 'us-east-2a')
        commands: tuple[tuple[str, tuple[str, ...]], ...] = (
            ('remove-images', ('remove-images', '--approve-destroy')),
            ('retire-gate-regions', ('retire-gate-regions', '--approve-destroy')),
            ('down', ('down', '--approve-destroy')),
            ('gate-image', ('gate-image', '--approve-resources', '--image', str(self.bundle))),
            ('apply', ('apply', '--approve-resources')),
            ('up --workload gates', ('up', '--workload', 'gates', '--approve-resources')),
            ('up --trial-instance-types-only',
             ('up', '--workload', 'gates', '--trial-instance-types-only', '--approve-resources')),
        )
        with (account_stack_lock(self.state, shared=True) as access,
              mock.patch.object(aws_trial, 'host_nixpkgs_revision', return_value='fixture'),
              mock.patch.object(deploy.Deployment, '_check_credentials') as credentials,
              mock.patch.object(deploy.Deployment, '_api') as api,
              mock.patch.object(admin_secrets, 'read_hidden') as prompt):
            self.assertIs(access, file_lock.LockResult.ACQUIRED)
            for command, arguments in commands:
                argv = ['deploy.py', *arguments, '--settings', str(self.settings), '--directory', str(self.state)]
                with (self.subTest(command=command), mock.patch.object(sys, 'argv', argv),
                      redirect_stderr(StringIO()) as errors, redirect_stdout(StringIO()) as output):
                    self.assertEqual(deploy.main(), 1)
                    self.assertEqual(errors.getvalue(),
                                     f'aws_deploy: {command}: Gate launches hold the AWS account lock. '
                                     + 'Try again in a minute.\n')
                    verdict = (f'Deploy failed: {command}: Gate launches hold the AWS account lock. '
                               + 'Try again in a minute. Exit code 1.\n') if arguments[0] == 'up' else ''
                    self.assertEqual(output.getvalue(), verdict)
        credentials.assert_not_called()
        api.assert_not_called()
        prompt.assert_not_called()

    def test_remove_hana_snapshots_refuses_both_if_an_image_uses_one(self) -> None:
        status, output, errors, calls = self.run_hana_snapshot_removal(approve=True, used=True)
        self.assertEqual(status, 1)
        self.assertIn('Images ami-disabled', output)
        self.assertIn('An image uses an old Hana snapshot', errors)
        self.assertEqual([call[0] for call in calls], ['describe-snapshots', 'describe-images'])

    def test_remove_hana_snapshots_refuses_another_id(self) -> None:
        argv = ['deploy.py', 'remove-hana-snapshots', 'snap-00000000000000000', '--approve-destroy']
        with (mock.patch.object(sys, 'argv', argv), mock.patch.object(deploy, 'Deployment') as deployment,
              self.assertRaises(SystemExit) as stopped, redirect_stderr(StringIO())):
            _ = deploy.main()
        self.assertEqual(stopped.exception.code, 2)
        deployment.assert_not_called()
        status, _, errors, calls = self.run_hana_snapshot_removal(approve=True, first_id=argv[2])
        self.assertEqual(status, 1)
        self.assertIn('AWS returned an unexpected snapshot record', errors)
        self.assertEqual([call[0] for call in calls], ['describe-snapshots'])

    def test_remove_hana_snapshots_skips_an_absent_snapshot(self) -> None:
        first, second = teardown.OLD_HANA_SNAPSHOTS
        status, output, errors, calls = self.run_hana_snapshot_removal(approve=True, first_id=None)
        self.assertEqual(status, 0, errors)
        self.assertIn(f'{first}  absent  Images none', output)
        self.assertEqual(calls[2:], [('delete-snapshot', '--snapshot-id', second)])

    def test_remove_gate_image_dry_run_needs_no_credentials_and_writes_nothing(self) -> None:
        self.credentials.unlink()
        before = {path: path.read_bytes() for path in self.root.rglob('*') if path.is_file()}
        with mock.patch.object(admin_secrets.AdminSecretSession, 'get') as credentials, redirect_stdout(StringIO()) as output:
            self.assertTrue(self.deployment().remove_images())
        credentials.assert_not_called()
        self.assertIn('remove-images --approve-destroy', output.getvalue())
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob('*') if path.is_file()}, before)

    def test_gate_image_cleanup_keeps_linked_paths(self) -> None:
        from scripts.aws_target import teardown

        state = self.root / 'real-state'
        folder = state / 'gate-image'
        folder.mkdir(parents=True)
        marker = folder / 'image.json'
        _ = marker.write_text('fixture image')
        alias = self.root / 'state-alias'
        alias.symlink_to(state, target_is_directory=True)
        linked_image_state = self.root / 'linked-image-state'
        linked_image_state.mkdir()
        linked_image = linked_image_state / 'gate-image'
        linked_image.symlink_to(folder, target_is_directory=True)
        missing_image_state = self.root / 'missing-image-state'
        missing_image_state.mkdir()
        (missing_image_state / 'gate-image').symlink_to(self.root / 'missing-image')
        api = aws_target.AwsCli('fixture', 'us-east-1', 1)
        for directory in (alias, linked_image_state, missing_image_state):
            with (self.subTest(directory=directory),
                  mock.patch.object(api, 'call', side_effect=AssertionError('unexpected AWS call')) as call,
                  redirect_stdout(StringIO()) as output):
                self.assertIsInstance(teardown.remove_gate_images(api, directory, lambda: self.now),
                                      teardown.GateImageRemovalRefused)
                call.assert_not_called()
                self.assertIn(f'kept for a manual removal list: {directory / "gate-image"} (teardown,',
                              output.getvalue())
        self.assertEqual(marker.read_text(), 'fixture image')
        self.assertTrue(alias.is_symlink())
        self.assertTrue(linked_image.is_symlink())
        self.assertTrue((missing_image_state / 'gate-image').is_symlink())

    def test_remove_images_reports_failure_for_a_linked_gate_image_and_can_retry(self) -> None:
        subject, fake = self.gate_image_fixture()
        folder = subject.directory / 'gate-image'
        saved = folder.with_name('saved-gate-image')
        _ = folder.rename(saved)
        folder.symlink_to(saved, target_is_directory=True)
        with redirect_stdout(StringIO()) as output:
            self.assertFalse(subject.remove_images(approve_destroy=True))
        self.assertIn(f'kept for a manual removal list: {folder} (teardown,', output.getvalue())
        self.assertIn('remove-images: refused:', output.getvalue())
        self.assertIn('remove-images: deleting the gate image and its snapshot failed after', output.getvalue())
        self.assertNotIn('remove-images: deleting the gate image and its snapshot done in', output.getvalue())
        self.assertTrue(folder.is_symlink())
        self.assertEqual((saved / 'image.json').read_text(), '{"image_id":"ami-old"}')
        self.assertTrue(fake.images)
        folder.unlink()
        _ = saved.rename(folder)
        with redirect_stdout(StringIO()):
            self.assertTrue(subject.remove_images(approve_destroy=True))
        self.assertFalse(folder.exists())
        self.assertEqual(fake.images, {})

    def test_remove_gate_image_switches_to_the_official_image_before_deleting_the_gate_image(self) -> None:
        subject, fake = self.gate_image_fixture()
        with redirect_stdout(StringIO()) as output:
            self.assertTrue(subject.remove_images(approve_destroy=True))
        self.assertIn('remove-images: done', output.getvalue())
        manifest = remote.read_record(fake.manifest)
        home = ledger.rows(manifest, 'regions')[0]
        self.assertEqual((home['image'], home['version'], manifest['revision']), ('ami-fixture', '2', 'f' * 40))
        self.assertEqual(len(fake.gate_changes), 2)
        for index, change in enumerate(fake.gate_changes):
            template = ledger.mapping(change['Template'])
            self.assertEqual(ledger.mapping(template['Resources'])['GateExpiryFunction'], {'live': 'keep'})
            image_policy = ledger.mapping(ledger.mapping(ledger.mapping(
                ledger.mapping(template['Resources'])['GateScalerPolicy'])['Properties'])['PolicyDocument'])
            statements = ledger.rows(image_policy, 'Statement')
            rows = ledger.rows(change, 'Parameters')
            self.assertEqual(next(row for row in rows if row['ParameterKey'] == 'VpcId'),
                             {'ParameterKey': 'VpcId', 'UsePreviousValue': True})
            image_parameter = next(row for row in rows if row['ParameterKey'] == 'GateImage')
            if index == 0:
                self.assertEqual(statements[-1], {'Sid': 'GateImageTransition', 'Effect': 'Allow',
                    'Action': ['ec2:RunInstances'], 'Resource': {
                        'Fn::Sub': 'arn:${AWS::Partition}:ec2:${AWS::Region}::image/ami-old'}})
                self.assertEqual(image_parameter, {'ParameterKey': 'GateImage', 'ParameterValue': 'ami-fixture'})
            else:
                self.assertEqual(len(statements), 1)
                self.assertEqual(template, fake.live_template)
                self.assertEqual(image_parameter, {'ParameterKey': 'GateImage', 'UsePreviousValue': True})
        self.assertEqual(fake.launchable_images(), {'ami-fixture'})
        operations = [args[args.index('--region') + 3] for args in fake.commands]
        last_change = len(operations) - operations[::-1].index('execute-change-set') - 1
        self.assertLess(last_change, operations.index('deregister-image'))
        self.assertLess(operations.index('deregister-image'), operations.index('delete-snapshot'))
        self.assertEqual((fake.images, fake.snapshots), ({}, {}))
        self.assertFalse((subject.directory / 'gate-image').exists())
        self.assertFalse((subject.directory / 'image.json').exists())
        self.assertEqual([line for line in output.getvalue().splitlines() if line.startswith('kept:')], [])
        inventories = ledger.CostLedger(subject.directory).read_snapshot().inventories
        self.assertTrue(inventories[-1].builder_removed)
        self.assertEqual(inventories[-1].resources, (ledger.PricedResource('gate-shared', aws_config.money('1')),))
        # A second run finds nothing to change or delete.
        with redirect_stdout(StringIO()) as output:
            self.assertTrue(subject.remove_images(approve_destroy=True))
        self.assertIn('remove-images: nothing to remove', output.getvalue())
        self.assertEqual(len(fake.gate_changes), 2)

    def test_remove_images_keeps_images_that_the_list_does_not_name(self) -> None:
        for names, expected in ((frozenset[str](), {'ami-old', 'ami-builder'}),
                                (frozenset(('builder-old',)), {'ami-old'})):
            with self.subTest(names=names):
                subject, fake = self.gate_image_fixture('keep-' + str(len(names)), image_removal=names)
                with redirect_stdout(StringIO()) as output:
                    self.assertTrue(subject.remove_images(approve_destroy=True))
                kept = ['kept: gate-old in us-east-1: not in the image removal list']
                if not names:
                    kept.append('kept: builder-old in us-east-1: not in the image removal list')
                self.assertEqual([line for line in output.getvalue().splitlines() if line.startswith('kept:')], kept)
                self.assertEqual(set(fake.images), expected)
                self.assertEqual(set(fake.snapshots), {'snap-old'} if names else {'snap-old', 'snap-builder'})
                self.assertEqual(fake.gate_changes, [])
                self.assertEqual(ledger.rows(remote.read_record(fake.manifest), 'regions')[0]['image'], 'ami-old')
                self.assertTrue((subject.directory / 'gate-image/image.json').exists())
                self.assertEqual((subject.directory / 'image.json').exists(), not names)

    def test_remove_images_preserves_regional_stacks_and_copied_images(self) -> None:
        for cpu in ('', 'ami-home-cpu'):
            with self.subTest(cpu=cpu):
                subject, fake = self.gate_image_fixture(cpu, image_removal=frozenset(
                    ('gate-old', 'builder-old', 'home-cpu', 'west-cpu')))
                manifest = aws_config.gate_deployment(fake.manifest, 'us-east-1')
                home = ledger.rows(manifest, 'regions')[0]
                regional: dict[str, object] = {'region': 'us-west-2', 'stack': 'fixture-west', 'image': 'ami-west'}
                records = {'regional-stacks.json': {'us-west-2': 'fixture-west'},
                           'regional-images.json': {'copy': {'region': 'us-west-2', 'image': 'ami-west'}}}
                for name, record in records.items():
                    _ = (subject.directory / name).write_text(json.dumps(record))
                before = {name: (subject.directory / name).read_bytes() for name in records}
                registration = subject.directory / deploy.CPU_GATE_IMAGE_STATE
                if cpu:
                    home.update(image='ami-fixture', cpu_image=cpu)
                    regional['cpu_image'] = 'ami-west-cpu'
                    fake.image_parameter = 'ami-fixture'
                    fake.region_images = f'arn:aws:ec2:us-east-1::image/{cpu},arn:aws:ec2:us-west-2::image/ami-west-cpu'
                    fake.images[cpu] = {'ImageId': cpu}
                    fake.snapshots['snap-home-cpu'] = {'SnapshotId': 'snap-home-cpu', 'Tags': []}
                    images: dict[str, object] = {
                        **records['regional-images.json'],
                        'west-cpu': {'region': 'us-west-2', 'image': 'ami-west-cpu', 'cpu_gate': True, 'name': 'west-cpu'},
                        'west-old': {'region': 'us-west-2', 'image': 'ami-west-old', 'cpu_gate': True, 'name': 'west-old'},
                    }
                    before['regional-images.json'] = json.dumps(images).encode() + b'\n'
                    images['home-cpu'] = {'region': 'us-east-1', 'image': cpu, 'cpu_gate': True, 'name': 'home-cpu',
                                          'snapshots': ['snap-home-cpu']}
                    write_text_atomic(subject.directory / 'regional-images.json', json.dumps(images))
                    write_text_atomic(registration, json.dumps({'image': cpu}))
                manifest['regions'] = [home, regional]
                write_text_atomic(fake.manifest, json.dumps(manifest))
                with redirect_stdout(StringIO()) as output:
                    self.assertTrue(subject.remove_images(approve_destroy=True))
                self.assertEqual(ledger.rows(remote.read_record(fake.manifest), 'regions')[1], regional)
                self.assertEqual({name: (subject.directory / name).read_bytes() for name in records}, before)
                self.assertTrue(all(command[command.index('--region') + 1] == 'us-east-1' for command in fake.commands))
                if cpu:
                    self.assertIn('kept: west-cpu in us-west-2: outside the home region', output.getvalue())
                    self.assertIn('kept: west-old in us-west-2: not in the image removal list', output.getvalue())
                    self.assertEqual(fake.region_images, 'arn:aws:ec2:us-west-2::image/ami-west-cpu')
                    self.assertNotIn('cpu_image', ledger.rows(remote.read_record(fake.manifest), 'regions')[0])
                    self.assertEqual((fake.images, fake.snapshots), ({}, {}))
                    self.assertFalse(registration.exists())

    def test_remove_gate_image_reads_events_when_the_update_wait_fails(self) -> None:
        subject, fake = self.gate_image_fixture('waiter')
        fake.stack_events = [{'LogicalResourceId': 'GateLaunchTemplate', 'ResourceStatus': 'UPDATE_FAILED',
                              'ResourceStatusReason': 'Image ami-0123456789abcdef0 is unavailable to account 123456789012'}]
        with (redirect_stdout(StringIO()) as output,
              self.assertRaisesRegex(aws_target.AwsUnavailable, 'fixture stack waiter failure')):
            _ = subject.remove_images(approve_destroy=True)
        operations = [command[command.index('--region') + 3] for command in fake.commands]
        self.assertEqual(operations[-2:], ['wait', 'describe-stack-events'])
        self.assertEqual([line for line in output.getvalue().splitlines() if 'UPDATE_FAILED' in line], [
            'cloud-gate: GateLaunchTemplate UPDATE_FAILED: Image [redacted] is unavailable to account [redacted]'])
        self.assertIn('snap-old', fake.snapshots)

    def test_remove_gate_image_keeps_the_selected_image_launchable_when_a_step_fails(self) -> None:
        for failure in ('activate', 'waiter', 'manifest', 'narrow waiter'):
            with self.subTest(failure=failure):
                subject, fake = self.gate_image_fixture(failure)
                atomic_write = write_text_atomic
                def write(path: Path, text: str) -> None:
                    if path == fake.manifest and fake.failure == 'manifest':
                        raise OSError('fixture manifest write failure')
                    atomic_write(path, text)
                with mock.patch.object(deploy, 'write_text_atomic', side_effect=write), redirect_stdout(StringIO()):
                    with self.assertRaises((aws_target.AwsUnavailable, OSError)):
                        _ = subject.remove_images(approve_destroy=True)
                    selected = ledger.text(ledger.rows(remote.read_record(fake.manifest), 'regions')[0], 'image')
                    self.assertEqual(selected, 'ami-fixture' if failure == 'narrow waiter' else 'ami-old')
                    self.assertIn(selected, fake.launchable_images())
                    self.assertIn('snap-old', fake.snapshots)
                    self.assertTrue((subject.directory / 'gate-image').exists())
                    fake.failure = ''
                    self.assertTrue(subject.remove_images(approve_destroy=True))
                self.assertEqual(fake.launchable_images(), {'ami-fixture'})
                self.assertNotIn('snap-old', fake.snapshots)
                self.assertFalse((subject.directory / 'gate-image').exists())

    def gate_fixture(self, change: str = 'GateBucket', *, probe_faults: Mapping[str, str | tuple[str, ...]] | None = None,
                     has_gpu_target: bool = True, unoffered_gpu_type: str = '',
                     termination_decision: str = 'allowed', denied_region: str = '',
                     resource_specific_simulation: bool = False,
                     scaler_arn: str = 'arn:aws:iam::fixture-account:user/fixture-scaler',
                     regional_stacks: dict[str, dict[str, str]] | None = None,
                     cpu_images: bool = False, prompt: bool = False
                     ) -> tuple[deploy.Deployment, list[list[str]]]:
        subject = self.update_fixture()
        if prompt:
            credentials = subject.admin.get()

            def unlock() -> admin_secrets.AdminCredentials:
                print('Admin passphrase:')
                return credentials

            _ = self.enterContext(mock.patch.object(subject.admin, 'get', side_effect=unlock))
        self.set_clock(self.now + 1)
        self.configure_gate('machines=m7a.8xlarge cpu 32, m7a.4xlarge cpu 16\n'
            + 'test_machines=g4dn.2xlarge gpu 8, g6.2xlarge gpu 8\n'
            + 'spot_candidate_regions=us-east-2\n'
            + 'gpu_setup_dry_run_retry_timeout_s=1\ngpu_setup_dry_run_retry_interval_s=1')
        text_setting(self.settings, 'region', 'us-east-2')
        text_setting(self.settings, 'availability_zone', 'us-east-2a')
        text_setting(self.root / 'cloud_gate.conf', 'regions', 'us-east-2')
        if cpu_images:
            write_text_atomic(self.state / deploy.CPU_GATE_IMAGE_STATE, json.dumps({
                'image': 'ami-fixture-cpu', 'name': 'nixos-cpu-gate-fixture',
                'tools': {'revision': 'fixture-revision', 'packages': list(cloud_gate.settings().words('packages'))},
            }))

            def fixture_cpu_images(_api: aws_target.AwsCli, _settings: aws_config.DeploymentSettings,
                                   regions: tuple[str, ...], *_args: object) -> dict[str, str]:
                path = self.state / 'regional-images.json'
                saved = remote.read_record(path) if path.exists() else {}
                for region in regions:
                    saved[f'{region}:ami-fixture-cpu'] = {'region': region, 'image': 'ami-fixture-cpu',
                        'cpu_gate': True, 'release': 'nixos-cpu-gate-fixture'}
                write_text_atomic(path, json.dumps(saved))
                return {region: 'ami-fixture-cpu' for region in regions}

            _ = self.enterContext(mock.patch.object(subject, '_cpu_gate_images', side_effect=fixture_cpu_images))
        commands: list[list[str]] = []
        outputs = {'GateBucket': 'fixture-bucket', 'GateLaunchTemplate': 'fixture-template',
                   'GateLaunchVersion': '1', 'GateSecurityGroup': 'fixture-group', 'GateRoleId': 'fixture-role',
                   'GateProfileArn': 'fixture-profile', 'ScalerUserName': 'fixture-scaler'}
        faults = probe_faults or {}
        fault_attempts: dict[str, int] = {}
        probe_bodies: dict[str, bytes] = {}
        artifact_key = 'artifacts/gpu-size-trial/setup-probe.json'
        input_key = 'requests/gpu-size-trial/setup-probe.json'
        upload_id = 'fixture-upload'

        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            args = list(arguments)
            commands.append(args)
            region_index = args.index('--region')
            region = args[region_index + 1]
            operation = args[region_index + 3]
            reply: dict[str, object] = {}
            if regional_stacks is not None and region in regional_stacks and operation == 'describe-stacks':
                regional_stack = regional_stacks[region]
                if not regional_stack.get('StackStatus'):
                    return subprocess.CompletedProcess(args, 255, '', 'An error occurred (ValidationError): Stack does not exist')
                regional_outputs = {'GateLaunchTemplate': 'fixture-' + region, 'GateSecurityGroup': 'fixture-group',
                                    'GateLaunchVersion': regional_stack.get('launch_version', '1')}
                reply = {'Stacks': [{**regional_stack, 'Outputs': [
                    {'OutputKey': key, 'OutputValue': value} for key, value in regional_outputs.items()]}]}
            elif regional_stacks is not None and region in regional_stacks and operation == 'deploy':
                regional_stack = regional_stacks[region]
                if regional_stack.get('StackStatus'):
                    regional_stack['StackStatus'] = 'UPDATE_COMPLETE'
                    _ = regional_stack.setdefault('LastUpdatedTime', '2026-01-15T12:00:00Z')
                else:
                    regional_stack['StackStatus'] = 'CREATE_COMPLETE'
                _ = regional_stack.setdefault('StackId', 'fixture-stack-' + region)
            elif operation == 'describe-stacks':
                reply = {'Stacks': [{'Parameters': [{'ParameterKey': key} for key in
                    ('VpcId', 'NotificationEmail')]}]}
            elif operation == 'describe-route-tables':
                reply = {'RouteTables': [{'Associations': [{'Main': True}], 'Routes': [
                    {'DestinationCidrBlock': '0.0.0.0/0', 'State': 'active', 'GatewayId': 'igw-fixture'}]}]}
            elif operation == 'describe-subnets':
                reply = {'Subnets': [{'SubnetId': 'fixture-' + zone, 'AvailabilityZone': zone, 'State': 'available'}
                                    for zone in ('a', 'b')]}
            elif operation == 'get-caller-identity':
                reply = {'Account': 'fixture-account'}
            elif cpu_images and operation == 'describe-images' and '--image-ids' in args:
                reply = {'Images': [{'ImageId': args[args.index('--image-ids') + 1], 'State': 'available'}]}
            elif operation == 'describe-change-set':
                reply = {'Status': 'CREATE_COMPLETE', 'Changes': [{'ResourceChange': {'LogicalResourceId': change, 'Action': 'Modify'}}]}
            elif operation == 'simulate-principal-policy':
                self.assertEqual(args[:7], ['aws', '--profile', 'build-admin', '--region', 'us-east-1',
                                            'iam', 'simulate-principal-policy'])
                region = args[12].split(':')[3]
                self.assertEqual(args[7:13], ['--policy-source-arn', 'arn:aws:iam::fixture-account:user/fixture-scaler',
                    '--action-names', 'ec2:TerminateInstances', '--resource-arns',
                    f'arn:aws:ec2:{region}:fixture-account:instance/i-00000000000000000'])
                self.assertEqual(args[13], '--context-entries')
                saved = remote.read_record(self.state / 'gate-deployment.json')
                self.assertEqual(json.loads(args[14]), [
                    {'ContextKeyName': 'ec2:ResourceTag/GateDeployment', 'ContextKeyType': 'string',
                     'ContextKeyValues': [saved['deployment_id']]},
                    {'ContextKeyName': 'ec2:ResourceTag/Workload', 'ContextKeyType': 'string',
                     'ContextKeyValues': ['cloud-claude-gate']},
                    {'ContextKeyName': 'aws:RequestedRegion', 'ContextKeyType': 'string',
                     'ContextKeyValues': [region]},
                ])
                self.assertEqual(args[15:], ['--no-paginate', '--output', 'json'])
                if faults.get(operation) == 'AccessDenied':
                    return subprocess.CompletedProcess(args, 1, '',
                        'An error occurred (AccessDenied) when calling the SimulatePrincipalPolicy operation: private diagnostic')
                decision = 'explicitDeny' if region == denied_region else termination_decision
                evaluation: dict[str, object] = {'EvalActionName': 'ec2:TerminateInstances',
                    'EvalResourceName': args[12], 'EvalDecision': decision}
                if resource_specific_simulation:
                    evaluation['EvalResourceName'] = 'arn:${Partition}:ec2:${Region}:${Account}:instance/${InstanceId}'
                    evaluation['ResourceSpecificResults'] = [
                        {'EvalResourceName': args[12], 'EvalResourceDecision': decision}]
                reply = {'EvaluationResults': [evaluation]}
            elif operation not in ('create-change-set', 'execute-change-set', 'delete-change-set', 'wait'):
                raise AssertionError(operation)
            return subprocess.CompletedProcess(args, 0, json.dumps(reply), '')

        self.gate_admin_api = aws_target.AwsCli('build-admin', 'us-east-1', 1, execute=execute)
        _ = self.enterContext(mock.patch.object(subject, '_api', return_value=self.gate_admin_api))
        _ = self.enterContext(mock.patch.object(subject, '_stack', return_value=outputs))
        _ = self.enterContext(mock.patch.object(aws_trial, 'host_nixpkgs_revision', return_value='fixture-revision'))
        _ = self.enterContext(mock.patch.object(gate_source, 'prepare_tools',
                                               return_value=('/nix/store/' + 'a' * 32 + '-fixture',)))

        def scaler(arguments: Sequence[str], *, env: dict[str, str] | None = None,
                   **_options: object) -> subprocess.CompletedProcess[str]:
            args = list(arguments)
            commands.append(args)
            profile = conf.read(self.settings).text('credentials_profile')
            self.assertEqual(args[:5], ['aws', '--profile', profile, '--region', 'us-east-2'])
            self.assertEqual({key: value for key, value in (env or {}).items() if key.startswith('AWS_')}, {
                'AWS_SHARED_CREDENTIALS_FILE': str(self.credentials), 'AWS_EC2_METADATA_DISABLED': 'true'})
            saved = remote.read_record(self.state / 'gate-deployment.json')
            service, operation = args[5:7]
            dry_run = operation in ('run-instances', 'terminate-instances')
            self.assertEqual('--dry-run' in args, dry_run)
            reply: dict[str, object] = {}
            name = operation
            if operation == 'get-caller-identity':
                self.assertEqual(service, 'sts')
                self.assertEqual(args[7:], ['--output', 'json'])
                reply = {'Arn': scaler_arn}
            elif operation == 'describe-instances':
                self.assertEqual(service, 'ec2')
                self.assertIn('Name=instance-lifecycle,Values=spot', args)
                tags = [{'Key': 'Workload', 'Value': 'cloud-claude-gate'}, {'Key': 'GpuSizeTrial', 'Value': 'fixture-trial'}]
                instances: list[dict[str, object]] = [{'InstanceId': 'fixture-foreign-box',
                    'Tags': [*tags, {'Key': 'GateDeployment', 'Value': 'another-deployment'}]}]
                if has_gpu_target:
                    instances.append({'InstanceId': 'fixture-gpu-box',
                        'Tags': [*tags, {'Key': 'GateDeployment', 'Value': saved['deployment_id']}]})
                reply = {'Reservations': [{'Instances': instances}]}
            elif operation in ('describe-instance-type-offerings', 'describe-spot-price-history'):
                self.assertEqual(service, 'ec2')
                if operation == 'describe-instance-type-offerings':
                    types = args[-3].removeprefix('Name=instance-type,Values=').split(',')
                    reply = {'InstanceTypeOfferings': [{'InstanceType': size,
                        'Location': 'c' if size == unoffered_gpu_type else 'b' if size == 'g4dn.2xlarge' else 'a'}
                        for size in types]}
            elif operation == 'get-service-quota':
                self.assertEqual(service, 'service-quotas')
                self.assertIn('L-3819A6DF', args)
                reply = {'Quota': {'Value': 48}}
            elif operation == 'get-cost-and-usage':
                self.assertEqual(service, 'ce')
                self.assertEqual(args[9:17], ['--granularity', 'DAILY', '--metrics', 'UnblendedCost',
                    'UsageQuantity', '--group-by', 'Type=DIMENSION,Key=USAGE_TYPE', '--filter'])
                self.assertIn('--no-paginate', args)
                reply = account_reply(args)
            elif operation == 'export-credentials':
                self.assertEqual(service, 'configure')
                self.assertEqual(args[7:9], ['--format', 'process'])
                reply = {'AccessKeyId': 'fixture-key', 'SecretAccessKey': 'fixture-secret'}
            elif operation == 'run-instances':
                self.assertEqual(service, 'ec2')
                launch = ledger.mapping(cast(object, json.loads(args[args.index('--cli-input-json') + 1])))
                name += ' ' + ledger.text(launch, 'InstanceType')
            elif operation == 'terminate-instances':
                self.assertEqual(service, 'ec2')
                self.assertTrue(has_gpu_target)
                self.assertEqual(args[7:9], ['--instance-ids', 'fixture-gpu-box'])
            elif operation in ('put-object', 'list-objects-v2', 'get-object'):
                self.assertEqual(service, 's3api')
                probe_key = args[10]
                self.assertIn(probe_key, (artifact_key, input_key))
                if probe_key == input_key:
                    name += ' inputs'
                self.assertEqual(args[7:11], ['--bucket', outputs['GateBucket'],
                    '--prefix' if operation == 'list-objects-v2' else '--key', probe_key])
                if operation == 'put-object':
                    probe_bodies[probe_key] = Path(args[args.index('--body') + 1]).read_bytes()
                    self.assertTrue(probe_bodies[probe_key])
                elif operation == 'list-objects-v2':
                    self.assertEqual(probe_key, artifact_key)
                    self.assertEqual(args[11:14], ['--max-keys', '1', '--no-paginate'])
                    reply = {'Contents': [{'Key': probe_key}]} if probe_key in probe_bodies else {}
                else:
                    _ = Path(args[-3]).write_bytes(probe_bodies[probe_key])
            elif operation in ('create-multipart-upload', 'abort-multipart-upload'):
                self.assertEqual(service, 's3api')
                self.assertEqual(args[7:11], ['--bucket', outputs['GateBucket'], '--key', input_key])
                if operation == 'create-multipart-upload':
                    reply = {'UploadId': upload_id}
                else:
                    self.assertEqual(args[11:13], ['--upload-id', upload_id])
            else:
                raise AssertionError(operation)
            default_code = 'DryRunOperation' if dry_run else ''
            scripted = faults.get(name, default_code)
            if isinstance(scripted, tuple):
                position = fault_attempts.get(name, 0)
                fault_attempts[name] = position + 1
                code = scripted[position] if position < len(scripted) else default_code
            else:
                code = scripted
            if code == 'TimeoutExpired':
                raise subprocess.TimeoutExpired(operation, 1)
            if code:
                action = ''.join(word.title() for word in operation.split('-'))
                return subprocess.CompletedProcess(args, 1, '',
                    f'An error occurred ({code}) when calling the {action} operation: private diagnostic '
                    + 'https://fixture-bucket.example/fixture-key arn:aws:ec2:us-east-2:fixture-account:instance/i-fixture')
            return subprocess.CompletedProcess(args, 0, json.dumps(reply), '')

        subject.execute = scaler
        # A gate deploy reads prices at its end; the fixture keeps that read local.
        _ = self.enterContext(mock.patch.object(deploy, 'read_price_snapshot', return_value=0))
        _ = self.enterContext(mock.patch.object(ledger, '_send_cost_notice', return_value=True))
        return subject, commands

    def gate_command(self, subject: deploy.Deployment, code: int, *, approved: bool = True,
                     refresh: Callable[[], None] = lambda: None) -> str:
        argv = ['deploy.py', 'up', '--workload', 'gates']
        if approved:
            argv.append('--approve-resources')

        def notice(_args: deploy.DeploymentArguments) -> None:
            print('Page refresh notice', file=sys.stderr)
            refresh()

        with (mock.patch.object(deploy, 'Deployment', return_value=subject), mock.patch.object(sys, 'argv', argv),
              mock.patch.object(deploy, '_refresh_image_page', side_effect=notice),
              redirect_stdout(StringIO()) as output, redirect_stderr(output)):
            self.assertEqual(deploy.main(), code, output.getvalue())
        return output.getvalue()

    def test_up_defaults_to_gate_deploy(self) -> None:
        with (mock.patch.object(sys, 'argv', ['deploy.py', 'up', '--approve-resources']),
              mock.patch.object(deploy.Deployment, 'gate_up', return_value=True) as gates,
              mock.patch.object(deploy.Deployment, 'apply', return_value={}) as foundation,
              mock.patch.object(deploy, '_refresh_image_page'), redirect_stdout(StringIO()) as output):
            self.assertEqual(deploy.main(), 0)
        gates.assert_called_once_with(approve_resources=True)
        foundation.assert_not_called()
        self.assertEqual(output.getvalue(), 'Deploy passed.\n')

    def test_first_image_refusal_survives_another_read_error(self) -> None:
        subject, _ = self.gate_fixture(cpu_images=True)
        text_setting(self.root / 'cloud_gate.conf', 'regions', 'us-east-2 us-west-2')
        write_text_atomic(self.state / 'gate-deployment.json', json.dumps({
            'regions': [{'region': 'us-east-2', 'cpu_image': 'ami-east'},
                        {'region': 'us-west-2', 'cpu_image': 'ami-west'}],
            'cpu_gate_packages': list(cloud_gate.settings().words('packages'))}))
        with mock.patch.object(deploy, 'cpu_gate_image_available',
                               side_effect=[False, aws_target.AwsUnavailable('west denied')]):
            output = self.gate_command(subject, 1)
        self.assertIn('aws_deploy: west denied', output)
        self.assertEqual(output.splitlines()[-1], 'Deploy failed: us-east-2: no registration: run the image step. '
                         + 'Run the gate-image step or name the image in --image-removal-list. Exit code 1.')

    def test_missing_image_survives_cleanup_failure(self) -> None:
        subject, _ = self.gate_fixture()
        subject.image_removal = teardown.ImageRemovalList(frozenset({'old'}))
        with mock.patch.object(teardown, 'remove_regional_images', side_effect=aws_target.AwsUnavailable('cleanup failed')):
            output = self.gate_command(subject, 1)
        self.assertIn('aws_deploy: cleanup failed', output)
        self.assertEqual(output.splitlines()[-1], 'Deploy failed: us-east-2: no registration: run the image step. Exit code 1.')

    def test_wait_failure_survives_event_timeout(self) -> None:
        subject, _ = self.gate_fixture(cpu_images=True)
        assert self.gate_admin_api is not None
        call = self.gate_admin_api.call

        def fail_wait(operation: str, *args: str, service: str = 'ec2',
                      timeout_s: float | None = None) -> dict[str, object]:
            if operation == 'wait' and args[0] == 'stack-update-complete':
                raise aws_target.AwsUnavailable('stack wait failed')
            if operation == 'describe-stack-events':
                raise aws_target.AwsUnavailable('event timeout')
            return call(operation, *args, service=service, timeout_s=timeout_s)

        with mock.patch.object(self.gate_admin_api, 'call', side_effect=fail_wait):
            output = self.gate_command(subject, 1)
        self.assertIn('aws_deploy: event timeout', output)
        self.assertEqual(output.splitlines()[-1], 'Deploy failed: stack wait failed. Exit code 1.')

    def test_execute_failure_and_failed_deletion_do_not_imply_an_unused_change_set(self) -> None:
        subject, _ = self.gate_fixture(cpu_images=True)
        assert self.gate_admin_api is not None
        call = self.gate_admin_api.call
        failed: list[str] = []

        def lose_reply(operation: str, *args: str, service: str = 'ec2',
                       timeout_s: float | None = None) -> dict[str, object]:
            if operation in ('execute-change-set', 'delete-change-set'):
                failed.append(operation)
                raise aws_target.AwsUnavailable(operation + ' failed')
            return call(operation, *args, service=service, timeout_s=timeout_s)

        with mock.patch.object(self.gate_admin_api, 'call', side_effect=lose_reply):
            output = self.gate_command(subject, 1)
        self.assertEqual(failed, ['execute-change-set', 'delete-change-set'])
        self.assertNotIn('an unused change set stays in AWS', output)
        self.assertEqual(output.splitlines()[-1], 'Deploy failed: execute-change-set failed. Exit code 1.')

    def test_gate_reads_retry_settings_before_the_first_probe(self) -> None:
        subject, _ = self.gate_fixture(cpu_images=True)
        whole = conf.ConfigRead.whole

        def missing_timeout(values: conf.ConfigRead, key: str) -> int:
            if key == 'gpu_setup_dry_run_retry_timeout_s':
                raise ValueError('missing retry timeout')
            return whole(values, key)

        with mock.patch.object(conf.ConfigRead, 'whole', missing_timeout):
            output = self.gate_command(subject, 1)
        self.assertNotIn('gate-setup probe:', output)
        self.assertEqual(output.splitlines()[-1], 'Deploy failed: missing retry timeout. Exit code 1.')

    def test_unused_change_set_warning_preserves_success(self) -> None:
        subject, _ = self.gate_fixture(cpu_images=True)
        assert self.gate_admin_api is not None
        call = self.gate_admin_api.call

        def leave_change(operation: str, *args: str, service: str = 'ec2',
                      timeout_s: float | None = None) -> dict[str, object]:
            if operation == 'describe-change-set':
                return {'Status': 'FAILED', 'StatusReason': 'No changes'}
            if operation == 'delete-change-set':
                raise aws_target.AwsUnavailable('delete denied')
            return call(operation, *args, service=service, timeout_s=timeout_s)

        with mock.patch.object(self.gate_admin_api, 'call', side_effect=leave_change):
            output = self.gate_command(subject, 0)
        self.assertIn('cloud-gate: the stack is up to date', output)
        self.assertEqual(output.count('cloud-gate: an unused change set stays in AWS. It has no effect.'), 1)
        self.assertEqual(output.splitlines()[-1], 'Deploy passed.')

    def test_prepare_tools_reports_only_failed_nix_calls(self) -> None:
        path = '/nix/store/' + 'a' * 32 + '-fixture'

        def nix(args: Sequence[str], *, stderr: int | None = None, **_options: object) -> str:
            operation = args[3]
            message = operation + ' diagnostic\n'
            if stderr != subprocess.PIPE:
                print(message, end='', file=sys.stderr)
            if operation == failure:
                raise subprocess.CalledProcessError(1, args, stderr=message if stderr == subprocess.PIPE else None)
            return json.dumps([path])

        for failure in ('', 'eval', 'path-info'):
            with (self.subTest(failure=failure), mock.patch.object(subprocess, 'check_output', side_effect=nix),
                  redirect_stderr(StringIO()) as errors):
                if failure:
                    with self.assertRaises(gate_source.GateToolsUnavailable):
                        _ = gate_source.prepare_tools('a' * 40, ['git'])
                else:
                    self.assertEqual(gate_source.prepare_tools('a' * 40, ['git']), (path,))
                self.assertEqual(errors.getvalue(), failure + ' diagnostic\n' if failure else '')

    def test_gate_usage_verdict_after_parsing(self) -> None:
        for flags in (['--check'], ['--dry-run'], ['--trial-instance-type', 'fixture'], ['--unknown']):
            with (self.subTest(flags=flags), mock.patch.object(sys, 'argv', ['deploy.py', 'up', '--workload', 'gates', *flags]),
                  redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors):
                with self.assertRaises(SystemExit) as stopped:
                    _ = deploy.main()
                self.assertEqual(stopped.exception.code, 2)
                cause = errors.getvalue().splitlines()[-1].split(': error: ')[1]
                expected = '' if flags == ['--unknown'] else f'Deploy failed: {cause} Exit code 2.\n'
                self.assertEqual(output.getvalue(), expected)

    def test_omitted_and_empty_image_lists(self) -> None:
        path = self.root / 'empty-list'
        write_text_atomic(path, '')
        for options in ([], ['--image-removal-list', str(path)]):
            with (self.subTest(options=options), mock.patch.object(sys, 'argv', ['deploy.py', 'up', '--workload', 'gates', *options]),
                  mock.patch.object(deploy.Deployment, 'gate_up', return_value=True),
                  mock.patch.object(deploy, 'Deployment', wraps=deploy.Deployment) as create, redirect_stdout(StringIO())):
                self.assertEqual(deploy.main(), 0)
                names = cast(frozenset[str] | None, create.call_args.kwargs['image_removal'])
                self.assertEqual(names, frozenset() if options else None)
                self.assertEqual(teardown.ImageRemovalList(names).supplied, bool(options))

    def test_gate_command_two_regions(self) -> None:
        subject, _ = self.gate_fixture(cpu_images=True, prompt=True)
        west = 'us-west-2'
        text_setting(self.root / 'cloud_gate.conf', 'regions', 'us-east-2 ' + west)
        network = deploy.RegionalNetwork(west, 'fixture-vpc', [], 'ami-fixture')
        stack: dict[str, object] = {'region': west, 'image': 'ami-fixture', 'subnets': []}
        regions = [{'region': region, 'cpu_image': 'ami-fixture-cpu'} for region in ('us-east-2', west)]
        write_text_atomic(self.state / 'gate-deployment.json', json.dumps({
            'regions': regions, 'cpu_gate_packages': list(cloud_gate.settings().words('packages'))}))
        write_text_atomic(self.state / 'regional-images.json', json.dumps({
            row['region']: {'region': row['region'], 'cpu_gate': True, 'image': row['cpu_image'],
                            'release': 'nixos-cpu-gate-fixture'} for row in regions}))
        with (mock.patch.object(subject, 'regional_network', return_value=network),
              mock.patch.object(subject, 'regional_gate_stack', return_value=stack),
              mock.patch.object(teardown, 'saved_image_name', side_effect=AssertionError('Unexpected image name read'))):
            output = self.gate_command(subject, 0)
        self.assertNotRegex(output, 'kept|remov|skip|superseded', output)
        self.assertEqual(re.sub(r'done in \d+ s', 'done in N s', output), """Admin passphrase:
Gates clone the repository.
cloud-gate: checking the network and image in 1 regions: expected total is not yet measured
cloud-gate: us-west-2: checking the network and image (1 of 1)
cloud-gate: us-west-2: checking the network and image done in N s
up: updating the stack (can take several minutes)
cloud-gate: preparing the stack change (about 1 minute)
cloud-gate: the change updates GateBucket
cloud-gate: applying the change (several minutes)
up: updating the stack done in N s
cloud-gate: updating the gate stack in 1 regions: expected total is not yet measured
cloud-gate: us-west-2: updating the gate stack (1 of 1)
cloud-gate: us-west-2: updating the gate stack done in N s
CPU gate image: us-east-2: nixos-cpu-gate-fixture in use
CPU gate image: us-west-2: nixos-cpu-gate-fixture in use
cloud-gate: the stacks and images are ready
cloud-gate: Spot prices and quotas read
gate-setup probe: get-caller-identity: pass (OK)
gate-setup probe: describe-instances: pass (OK)
gate-setup probe: describe-instance-type-offerings: pass (OK)
gate-setup probe: describe-spot-price-history: pass (OK)
gate-setup probe: get-service-quota: pass (OK)
gate-setup probe: get-cost-and-usage: pass (OK)
gate-setup probe: run-instances g4dn.2xlarge: pass (test request, no box started)
gate-setup probe: run-instances g6.2xlarge: pass (test request, no box started)
gate-setup probe: terminate-instances: pass (test request, no box ended)
gate-setup probe: termination us-east-2: pass (permission test, no box ended)
gate-setup probe: export-credentials: pass (OK)
gate-setup probe: put-object: pass (OK)
gate-setup probe: list-objects-v2: pass (OK)
gate-setup probe: get-object: pass (OK)
gate-setup probe: put-object inputs: pass (OK)
gate-setup probe: get-object inputs: pass (OK)
gate-setup probe: create/abort-multipart-upload: pass (OK)
CPU gate image: us-east-2: available
CPU gate image: us-west-2: available
CPU gate images: 2 of 2 regions
Page refresh notice
Gates now use the packed files.
Deploy passed.
""")

    def test_gate_command_source(self) -> None:
        path = self.state / 'gate-deployment.json'
        pack: dict[str, object] = {'source_tool_paths': ['/nix/store/' + 'b' * 32 + '-previous']}
        subject, _ = self.gate_fixture(cpu_images=True)

        def check(output: str, start: str, end: str) -> None:
            lines = output.splitlines()
            self.assertEqual([line for line in lines if line.startswith('Gates ')], [start, end])
            self.assertEqual(lines[-2], end)

        packed = 'Gates use the packed files.'
        clone = 'Gates clone the repository.'
        with self.subTest('pack stays'):
            cloud_gate.save(path, pack)
            check(self.gate_command(subject, 0), packed, 'Gates still use the packed files: the deploy passed.')
        with self.subTest('setup fails'), mock.patch.object(subject, '_probe_gate_gpu', return_value=False):
            cloud_gate.save(path, pack)
            check(self.gate_command(subject, 1), packed, 'Gates now clone the repository.')
        with self.subTest('clone stays'), mock.patch.object(subject, '_probe_gate_gpu', return_value=False):
            path.unlink(missing_ok=True)
            check(self.gate_command(subject, 1), clone, 'Gates still clone the repository: the deploy failed.')
        with self.subTest('refusal'), mock.patch.object(gate_source, 'prepare_tools',
                                                       side_effect=gate_source.GateToolsUnavailable('fixture')):
            cloud_gate.save(path, pack)
            check(self.gate_command(subject, 1), packed, 'Gates still use the packed files: the deploy failed.')
        for error, code in ((RuntimeError('fixture'), 1), (KeyboardInterrupt(), 130)):
            with self.subTest(error=error), mock.patch.object(subject, '_fill_prices', side_effect=error):
                cloud_gate.save(path, pack)
                check(self.gate_command(subject, code), packed, 'Gates now clone the repository.')

    def test_gate_command_last_save(self) -> None:
        subject, _ = self.gate_fixture(cpu_images=True)
        save = cloud_gate.save

        def replace(path: Path, row: dict[str, object]) -> None:
            save(path, row)
            if 'source_tool_paths' in row:
                raise atomic_file.AtomicDurabilityUnconfirmed('folder sync failed')

        with mock.patch.object(cloud_gate, 'save', side_effect=replace):
            output = self.gate_command(subject, 1)
        self.assertEqual(output.splitlines()[-2:], ['Gates now use the packed files.',
                                                   'Deploy failed: folder sync failed. Exit code 1.'])

    def test_gate_command_refresh_interrupt(self) -> None:
        subject, _ = self.gate_fixture(cpu_images=True)

        def interrupt() -> None:
            raise KeyboardInterrupt

        output = self.gate_command(subject, 130, refresh=interrupt)
        self.assertEqual(output.splitlines()[-3:], ['Page refresh notice', 'Gates now use the packed files.',
                                                   'Deploy failed: interrupted. Exit code 130.'])
        self.assertEqual(output.count('Gates now'), 1)

    def test_gate_command_unreadable_end(self) -> None:
        subject, _ = self.gate_fixture(cpu_images=True)

        def fail() -> None:
            write_text_atomic(self.state / 'gate-deployment.json', '{')
            raise RuntimeError('original failure')

        output = self.gate_command(subject, 1, refresh=fail)
        self.assertIn('Gates clone the repository.', output)
        self.assertIn('aws_deploy: cannot read the final gate source.', output)
        self.assertEqual(output.splitlines()[-1], 'Deploy failed: original failure. Exit code 1.')

    def test_gate_command_needs_approval(self) -> None:
        subject = self.deployment()
        output = self.gate_command(subject, 1, approved=False)
        self.assertNotIn('Gates ', output)
        with mock.patch.object(subject.admin, 'get', side_effect=KeyboardInterrupt):
            stopped = self.gate_command(subject, 130)
        self.assertEqual(stopped, 'Deploy failed: interrupted. Exit code 130.\n')
        self.assertEqual(output.splitlines()[-1],
                         'Deploy failed: the user must pass --approve-resources at their terminal. Exit code 1.')

    def test_gate_command_busy_lock(self) -> None:
        with account_stack_lock(self.state, shared=True):
            output = self.gate_command(self.deployment(), 1)
        self.assertEqual(output.splitlines()[-1],
                         'Deploy failed: up --workload gates: Gate launches hold the AWS account lock. Try again in a minute. Exit code 1.')

    def test_gate_command_wrong_passphrase(self) -> None:
        subject, _ = self.gate_fixture(cpu_images=True)
        with mock.patch.object(subject, '_stack', side_effect=admin_secrets.SecretsRefused('check the passphrase')):
            output = self.gate_command(subject, 1)
        self.assertEqual(output.splitlines()[-1], 'Deploy failed: check the passphrase. Exit code 1.')

    def test_gate_command_aws_failure(self) -> None:
        subject, _ = self.gate_fixture(cpu_images=True)
        with mock.patch.object(subject, '_stack', side_effect=aws_target.AwsUnavailable('AWS failed...\nsecret_key=private')):
            output = self.gate_command(subject, 1)
        self.assertNotIn('private', output)
        self.assertEqual(output.splitlines()[-1], 'Deploy failed: AWS failed. Exit code 1.')

    def test_gate_command_exception(self) -> None:
        subject = self.deployment()
        with mock.patch.object(subject, 'gate_up', side_effect=RuntimeError('unexpected failure')):
            output = self.gate_command(subject, 1)
        self.assertEqual(output.splitlines()[-1], 'Deploy failed: unexpected failure. Exit code 1.')

    def test_gate_command_interrupt(self) -> None:
        subject = self.deployment()
        with mock.patch.object(subject, 'gate_up', side_effect=KeyboardInterrupt):
            output = self.gate_command(subject, 130)
        self.assertEqual(output.splitlines()[-1], 'Deploy failed: interrupted. Exit code 130.')

    def test_gate_command_first_failed_check(self) -> None:
        subject, _ = self.gate_fixture(cpu_images=True, probe_faults={'describe-instances': 'AccessDenied',
                                                                    'get-object': 'AccessDenied'})
        output = self.gate_command(subject, 1)
        self.assertEqual(output.splitlines()[-1], 'Deploy failed: describe-instances: fail (AccessDenied). Exit code 1.')

    def test_gate_up_reads_prices_at_once_after_the_stack_update(self) -> None:
        subject, _commands = self.gate_fixture()
        output = StringIO()
        with mock.patch.object(deploy, 'read_price_snapshot', return_value=0) as fill, redirect_stdout(output):
            self.assertFalse(subject.gate_up(approve_resources=True))
        fill.assert_called_once()
        self.assertEqual(fill.call_args.args, (self.settings, self.state))
        self.assertIs(cast(bool, fill.call_args.kwargs['force']), True)
        # The deploy shows the reasons, so it sends no alert; the hourly refresh still can.
        notify = cast(Callable[[str, object, float], bool], fill.call_args.kwargs['notify'])
        self.assertFalse(notify('fixture-key', object(), 1.0))
        self.assertIn('cloud-gate: Spot prices and quotas read', output.getvalue())

    def test_official_gate_inventory_uses_the_snapshot_cost_lock(self) -> None:
        subject, _commands = self.gate_fixture()
        book = ledger.CostLedger(self.state)
        hana = ledger.PricedResource(teardown.hana_snapshot_cost_name('us-east-2', 'nixos-hana-new'), Decimal('0.20'))
        lock_path = self.state / teardown.IMAGE_SNAPSHOT_COST_LOCK
        record_inventory = ledger.CostLedger.record_inventory
        def advance(seconds: float) -> None:
            self.set_clock(self.now + math.ceil(seconds))

        subject.pause = advance

        @contextmanager
        def snapshot_lock(path: Path) -> Generator[file_lock.LockResult]:
            self.assertEqual(path, lock_path)
            with file_lock.exclusive(path) as lock:
                previous = book.read_snapshot().inventories[-1]
                if hana not in previous.resources:
                    book.record_inventory(ledger.ResourceInventory(self.now, (*previous.resources, hana),
                        'Fixture Hana registration', builder_removed=previous.builder_removed))
                yield lock

        def check_write(current: ledger.CostLedger, inventory: ledger.ResourceInventory) -> None:
            if inventory.source == 'gate deployment':
                self.assertIs(file_lock.probe_existing_exclusive(lock_path), file_lock.LockAvailability.HELD)
                self.assertIn(hana, inventory.resources)
            record_inventory(current, inventory)

        with (mock.patch.object(teardown, 'exclusive', new=snapshot_lock),
              mock.patch.object(ledger.CostLedger, 'record_inventory', new=check_write),
              redirect_stdout(StringIO())):
            self.assertFalse(subject.gate_up(approve_resources=True))
        self.assertIn(hana, book.read_snapshot().inventories[-1].resources)

    def cpu_gate_artifact(self) -> tuple[Path, str, dict[str, object]]:
        text_setting(self.root / 'cloud_gate.conf', 'packages', 'git  \tpython3')
        tools: dict[str, object] = {
            'revision': 'fixture-revision', 'packages': ['git', 'python3'],
        }
        name = 'nixos-cpu-gate-fixture-aaaaaaaaaaaa'
        result = self.root / 'result'
        disk = self.root / 'aaaaaaaaaaaa-gate-image'
        (disk / 'nix-support').mkdir(parents=True)
        result.mkdir()
        (result / 'disk').symlink_to(disk)
        write_text_atomic(result / 'tools.json', json.dumps(tools))
        _ = (disk / 'fixture.raw').write_bytes(b'fixture')
        write_text_atomic(disk / 'nix-support/image-info.json', json.dumps({
            'file': str(disk / 'fixture.raw'), 'label': 'fixture', 'boot_mode': 'legacy-bios', 'logical_bytes': '21474836480',
        }))
        return result, name, tools

    @staticmethod
    def cpu_snapshot_quote(region: str, rate: str) -> dict[str, object]:
        quote = {'unit': 'GB-Mo', 'beginRange': '0', 'endRange': 'Inf', 'pricePerUnit': {'USD': rate}}
        return {'PriceList': [json.dumps({
            'product': {'attributes': {'regionCode': region, 'usagetype': 'FIX-EBS:SnapshotUsage'}},
            'terms': {'OnDemand': {'fixture': {'priceDimensions': {'fixture': quote}}}},
        })]}

    def test_gate_image_proof_counts_only_ec2_images_that_are_available(self) -> None:
        subject, _commands = self.gate_fixture()
        result, name, tools = self.cpu_gate_artifact()
        east, west, europe = 'us-east-2', 'us-west-2', 'eu-west-1'
        text_setting(self.root / 'cloud_gate.conf', 'regions', f'{east} {west} {europe}')
        write_text_atomic(self.state / deploy.CPU_GATE_IMAGE_STATE, json.dumps({
            'image': 'ami-east', 'name': name, 'tools': tools,
        }))
        write_text_atomic(self.state / 'gate-deployment.json', json.dumps({
            'cpu_gate_packages': tools['packages'],
            'regions': [{'region': west, 'cpu_image': 'ami-west'}, {'region': europe, 'cpu_image': 'ami-europe'}],
        }))
        reads: list[tuple[str, str]] = []

        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            args = list(arguments)
            region_index = args.index('--region')
            self.assertEqual(args[region_index + 2:region_index + 4], ['ec2', 'describe-images'])
            image = args[args.index('--image-ids') + 1]
            region = args[region_index + 1]
            reads.append((region, image))
            if region == europe:
                return subprocess.CompletedProcess(args, 1, '',
                    'An error occurred (InvalidAMIID.NotFound) when calling the DescribeImages operation: fixture gone')
            state = 'available' if region == east else 'pending'
            return subprocess.CompletedProcess(args, 0, json.dumps({'Images': [{'ImageId': image, 'State': state}]}), '')

        api = aws_target.AwsCli('fixture', east, 1, execute=execute)
        with mock.patch.object(subject, '_api', return_value=api), redirect_stdout(StringIO()) as output:
            self.assertFalse(subject.cpu_gate_image(result))
        self.assertEqual(reads, [(east, 'ami-east'), (west, 'ami-west'), (europe, 'ami-europe')])
        self.assertEqual(output.getvalue().splitlines()[-4:], [
            f'CPU gate image: {east}: available',
            f'CPU gate image: {west}: none (no registration: run the image step)',
            f'CPU gate image: {europe}: none (no registration: run the image step)',
            'CPU gate images: 1 of 3 regions',
        ])

    def test_gate_image_proof_reports_unreadable_regions_and_raises_the_first_error(self) -> None:
        subject, _commands = self.gate_fixture()
        result, name, tools = self.cpu_gate_artifact()
        east, west, europe = 'us-east-2', 'us-west-2', 'eu-west-1'
        text_setting(self.root / 'cloud_gate.conf', 'regions', f'{east} {west} {europe}')
        write_text_atomic(self.state / deploy.CPU_GATE_IMAGE_STATE, json.dumps({
            'image': 'ami-east', 'name': name, 'tools': tools,
        }))
        write_text_atomic(self.state / 'gate-deployment.json', json.dumps({
            'cpu_gate_packages': tools['packages'],
            'regions': [{'region': west, 'cpu_image': 'ami-west'}, {'region': europe, 'cpu_image': 'ami-europe'}],
        }))

        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            args = list(arguments)
            region_index = args.index('--region')
            self.assertEqual(args[region_index + 2:region_index + 4], ['ec2', 'describe-images'])
            region = args[region_index + 1]
            if region in (east, west):
                return subprocess.CompletedProcess(args, 1, '',
                    'An error occurred (UnauthorizedOperation) when calling the DescribeImages operation: ' + region)
            self.assertEqual(region, europe)
            images = {'Images': [{'ImageId': 'ami-europe', 'State': 'available'}]}
            return subprocess.CompletedProcess(args, 0, json.dumps(images), '')

        api = aws_target.AwsCli('fixture', east, 1, execute=execute)
        proof = [f'CPU gate image: {east}: unknown', f'CPU gate image: {west}: unknown',
                 f'CPU gate image: {europe}: available', 'CPU gate images: 1 of 3 regions']
        with mock.patch.object(subject, '_api', return_value=api):
            with (redirect_stdout(StringIO()) as output,
                  self.assertRaisesRegex(aws_target.AwsUnavailable, 'DescribeImages operation: ' + east)):
                _ = subject.cpu_gate_image(result)
            self.assertEqual(output.getvalue().splitlines()[-4:], proof)
            write_text_atomic(result / 'tools.json', '{}')
            with (redirect_stdout(StringIO()) as output,
                  self.assertRaisesRegex(deploy.DeploymentRefused, 'Build the CPU gate image with the current revision')):
                _ = subject.cpu_gate_image(result)
            self.assertEqual(output.getvalue().splitlines(), proof)

    def test_gate_up_prices_replacement_images_before_copy_and_removes_old_images_after_publication(self) -> None:
        west = 'us-west-2'
        east = 'us-east-2'
        subject, commands = self.gate_fixture(regional_stacks={west: {'StackStatus': 'UPDATE_COMPLETE',
            'StackId': 'fixture-stack-west'}})
        text_setting(self.root / 'cloud_gate.conf', 'regions', f'{east} {west}')
        result, name, tools = self.cpu_gate_artifact()
        images = self.state / 'regional-images.json'
        old_release = 'nixos-cpu-gate-old'
        omitted_release = 'nixos-cpu-gate-omitted'
        subject.image_removal = teardown.ImageRemovalList(frozenset((old_release, name, omitted_release)))
        write_text_atomic(images, json.dumps({
            f'{east}:ami-old-east': {'region': east, 'image': 'ami-old-east', 'cpu_gate': True,
                                    'snapshots': ['snap-old-east'], 'release': old_release},
            f'{west}:ami-old-east': {'region': west, 'image': 'ami-old-west', 'cpu_gate': True,
                                    'snapshots': ['snap-old-west'], 'release': old_release},
            f'{west}:ami-old-alias': {'region': west, 'image': 'ami-old-west', 'cpu_gate': True},
            f'{west}:ami-fixture': {'region': west, 'image': 'ami-official-west'},
        }))
        old = {'regions': [{'region': east, 'cpu_image': 'ami-old-east'}, {'region': west, 'cpu_image': 'ami-old-west'}]}
        manifest = self.state / 'gate-deployment.json'
        write_text_atomic(manifest, json.dumps(old))
        settings = aws_config.read_deployment_settings(self.settings)
        base = self.gate_admin_api
        assert base is not None
        book = ledger.CostLedger(self.state)
        planned = {teardown.cpu_snapshot_cost_name(region, old_release): Decimal('0.40') for region in (east, west)}
        teardown.record_cpu_snapshot_costs(self.state, subject.clock, planned)
        self.set_clock(self.now + 1)

        def advance(seconds: float) -> None:
            self.set_clock(self.now + math.ceil(seconds))

        subject.pause = advance
        calls: list[tuple[str, str]] = []
        attempts: dict[str, str] = {}
        deleted: list[str] = []
        policy: set[str] = {'ami-old-east', 'ami-old-west'}
        pending_policy: set[str] = set()
        home_cost = teardown.cpu_snapshot_cost_name(east, name)
        west_cost = teardown.cpu_snapshot_cost_name(west, name)
        rate = '0.051'
        registered = False
        copied = False
        stop_publish = True
        stop_narrow = False
        first_copy: list[tuple[str, str]] = []
        orphan_token = 'fixture-unconfirmed-copy-token'

        def costs() -> dict[str, Decimal]:
            return {row.name: row.usd_per_month for row in book.read_snapshot().inventories[-1].resources}

        def save_deployment(path: Path, record: dict[str, object]) -> None:
            if path == manifest and stop_publish and any(row.get('cpu_image') for row in ledger.rows(record, 'regions')):
                raise OSError('fixture stops before publishing the CPU images')
            write_text_atomic(path, json.dumps(record))

        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float, check: bool,
                    env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            nonlocal registered, copied, pending_policy
            args = list(arguments)
            region = args[args.index('--region') + 1]
            operation = args[args.index('--region') + 3]
            calls.append((operation, region))
            reply: dict[str, object]
            if operation == 'describe-images':
                cpu_source = (region == east and ('ami-cpu-east' in args or 'Name=name,Values=' + name in args))
                if cpu_source and registered:
                    rows = [{'ImageId': 'ami-cpu-east', 'Name': name, 'OwnerId': 'fixture-account', 'State': 'available',
                             'Description': deploy.cpu_gate_image_description(tools), 'Architecture': 'x86_64',
                             'VirtualizationType': 'hvm', 'RootDeviceName': settings.root_device_name,
                             'BlockDeviceMappings': [{'DeviceName': settings.root_device_name,
                                                      'Ebs': {'SnapshotId': 'snap-cpu-east', 'VolumeSize': 20}}]}]
                elif region == west and 'ami-failed' in args:
                    rows = [{'ImageId': 'ami-failed', 'State': 'failed'}]
                elif region == west and 'ami-missing' in args:
                    return subprocess.CompletedProcess(args, 1, '',
                        'An error occurred (InvalidAMIID.NotFound) when calling the DescribeImages operation: fixture gone')
                elif region == west and f'Name=tag:CpuGateCopyToken,Values={orphan_token}' in args:
                    rows = [{'ImageId': 'ami-orphan'}]
                elif any('tag:' in arg for arg in args):
                    rows = []
                elif '--image-ids' not in args:
                    if 'Name=name,Values=' + name in args:
                        rows = [{'ImageId': 'ami-cpu-west', 'BlockDeviceMappings': [
                            {'Ebs': {'SnapshotId': 'snap-cpu-west'}}]}] if copied and region == west else []
                    else:
                        rows = [{'ImageId': 'ami-official-west'}]
                else:
                    rows = [{'Name': 'nixos-official', 'OwnerId': 'official-owner'}]
                reply = {'Images': rows}
            elif operation == 'describe-snapshots':
                if any('tag:' in arg for arg in args) and region == east:
                    return subprocess.CompletedProcess(args, 0, '{"Snapshots":[]}', '')
                if region == west:
                    token = next(reversed(attempts))
                    self.assertEqual(args[args.index('--filters') + 1], 'Name=tag:CpuGateCopyToken,Values=' + token)
                    snapshot = {'ami-failed': 'snap-failed', 'ami-orphan': 'snap-orphan'}.get(attempts[token])
                    rows = [{'SnapshotId': snapshot}] if snapshot else []
                    return subprocess.CompletedProcess(args, 0, json.dumps({'Snapshots': rows}), '')
                if '--snapshot-ids' in args:
                    self.assertEqual(args[args.index('--snapshot-ids') + 1], 'snap-cpu-east')
                else:
                    self.assertEqual(args[args.index('--filters') + 1], 'Name=description,Values=' + name)
                reply = {'Snapshots': [{'SnapshotId': 'snap-cpu-east', 'StorageTier': 'standard', 'State': 'completed',
                                        'FullSnapshotSizeInBytes': 10 * 2**30, 'VolumeSize': 20}]}
            elif operation == 'register-image':
                self.assertEqual(region, east)
                self.assertIn('SnapshotId=snap-cpu-east', args[args.index('--block-device-mappings') + 1])
                self.assertEqual(args[args.index('--boot-mode') + 1], 'legacy-bios')
                registered = True
                reply = {'ImageId': 'ami-cpu-east'}
            elif operation == 'get-products':
                priced_region = next(arg.rsplit('=', 1)[1] for arg in args if 'Field=regionCode' in arg)
                reply = self.cpu_snapshot_quote(priced_region, rate if priced_region == west else '0.043')
            elif operation == 'describe-vpcs':
                reply = {'Vpcs': [{'VpcId': 'vpc-west'}]}
            elif operation == 'copy-image':
                self.assertEqual(region, west)
                self.assertEqual(args[args.index('--source-image-id') + 1], 'ami-cpu-east')
                self.assertEqual(args[args.index('--source-region') + 1], east)
                token = args[args.index('--client-token') + 1]
                if not attempts:
                    first_copy.extend(calls)
                    amounts = costs()
                    self.assertEqual(amounts[home_cost], Decimal('0.43'))
                    self.assertNotIn(west_cost, amounts)
                    self.assertTrue(planned.keys() <= amounts.keys())
                    attempts[token] = 'ami-failed'
                    return subprocess.CompletedProcess(args, 1, '', 'fixture lost the first copy reply')
                reply = {'ImageId': attempts.setdefault(token, 'ami-missing' if len(attempts) == 1 else 'ami-cpu-west')}
            elif operation == 'wait' and 'ami-failed' in args:
                self.assertEqual(costs()[west_cost], Decimal('0.50'))
                return subprocess.CompletedProcess(args, 1, '', 'fixture copy failed')
            elif operation == 'wait' and 'ami-missing' in args:
                return subprocess.CompletedProcess(args, 1, '', 'fixture copy disappeared')
            elif operation == 'wait' and 'ami-cpu-west' in args:
                copied = True
                reply = {}
            elif region == east and operation == 'get-template':
                reply = {'TemplateBody': json.loads(deploy.TEMPLATE.read_bytes())}
            elif region == east and operation == 'describe-stacks':
                reply = {'Stacks': [{'Parameters': [{'ParameterKey': 'GateRegionImages', 'ParameterValue': ','.join(
                    f'arn:aws:ec2:{east if resource.endswith("-east") else west}::image/{resource}'
                    for resource in sorted(policy))}]}]}
            elif region == east and operation == 'create-change-set':
                parameters = ledger.rows({'rows': json.loads(args[args.index('--parameters') + 1])}, 'rows')
                arns = next(ledger.text(row, 'ParameterValue') for row in parameters if row['ParameterKey'] == 'GateRegionImages')
                pending_policy = {arn.split('/')[-1] for arn in arns.split(',')}
                if stop_narrow and 'ami-old-east' not in pending_policy:
                    return subprocess.CompletedProcess(args, 1, '', 'fixture stops before removing the old permission')
                return base.execute(args, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)
            elif region == east and operation == 'execute-change-set':
                policy.clear()
                policy.update(pending_policy)
                selected = {row['cpu_image'] for row in ledger.rows(remote.read_record(manifest), 'regions')
                            if 'cpu_image' in row}
                self.assertTrue(selected <= policy)
                return base.execute(args, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)
            elif operation == 'simulate-principal-policy':
                arn = args[args.index('--resource-arns') + 1]
                reply = {'EvaluationResults': [{'EvalActionName': 'ec2:TerminateInstances',
                                                'EvalResourceName': arn, 'EvalDecision': 'allowed'}]}
            elif operation in ('deregister-image', 'delete-snapshot'):
                target = '--image-id' if operation == 'deregister-image' else '--snapshot-id'
                prefix = 'ami' if operation == 'deregister-image' else 'snap'
                resource = args[args.index(target) + 1]
                self.assertNotIn(resource, deleted)
                deleted.append(resource)
                if resource.startswith(f'{prefix}-old-'):
                    self.assertTrue(registered and copied)
                    self.assertEqual([row['cpu_image'] for row in ledger.rows(remote.read_record(manifest), 'regions')],
                                     ['ami-cpu-east', 'ami-cpu-west'])
                    self.assertEqual(resource, f'{prefix}-old-{"east" if region == east else "west"}')
                if resource in ('ami-cpu-west', 'snap-cpu-west'):
                    self.assertNotIn('ami-cpu-west', policy)
                    self.assertNotIn('cpu_image', ledger.rows(remote.read_record(manifest), 'regions')[1])
                reply = {}
            else:
                return base.execute(args, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)
            return subprocess.CompletedProcess(args, 0, json.dumps(reply), '')

        api = aws_target.AwsCli('build-admin', east, 1, execute=execute)
        with (mock.patch.object(subject, '_api', return_value=api),
              mock.patch.object(cloud_gate, 'save', side_effect=save_deployment)):
            with redirect_stdout(StringIO()) as image_output:
                self.assertTrue(subject.cpu_gate_image(result, approve_resources=True))
            self.assertEqual(image_output.getvalue().splitlines()[-3:], [
                f'CPU gate image: {east}: available',
                f'CPU gate image: {west}: none (packages differ from the live list)',
                'CPU gate images: 1 of 2 regions',
            ])
            self.assertEqual(costs()[home_cost], Decimal('0.43'))
            with redirect_stdout(StringIO()) as refused, self.assertRaisesRegex(deploy.DeploymentRefused, '0.50 USD'):
                _ = subject.gate_up(approve_resources=True)
            self.assertIn('10,737,418,240 stored bytes', refused.getvalue())
            self.assertIn(f'{west}: 0.510000 USD per month', refused.getvalue())
            self.assertNotIn(('copy-image', west), calls)
            self.assertEqual(remote.read_record(manifest), old)
            rate = '0.05'
            limit = conf.read(self.settings).text('monthly_limit_usd')
            for cap, reason in (('0.01', 'monthly_limit'), ('1.50', 'monthly_limit: CPU gate copy')):
                with self.subTest(monthly_limit=cap):
                    before_guard = book.read_snapshot().inventories
                    text_setting(self.settings, 'monthly_limit_usd', cap)
                    with redirect_stdout(StringIO()), self.assertRaisesRegex(deploy.DeploymentRefused, reason):
                        _ = subject.gate_up(approve_resources=True)
                    self.assertNotIn(('copy-image', west), calls)
                    self.assertNotIn(west_cost, costs())
                    self.assertEqual(book.read_snapshot().inventories, before_guard)
            text_setting(self.settings, 'monthly_limit_usd', limit)
            for interruption in ('lost the first copy reply', 'copy failed', 'copy disappeared',
                                 'stops before publishing the CPU images'):
                with (self.subTest(interruption=interruption), redirect_stdout(StringIO()),
                      self.assertRaisesRegex((OSError, aws_target.AwsUnavailable), interruption)):
                    _ = subject.gate_up(approve_resources=True)
                self.assertEqual(remote.read_record(manifest), old)
                if interruption == 'lost the first copy reply':
                    self.assertNotIn(west_cost, costs())
            self.assertEqual(len(attempts), 3)
            self.assertEqual(calls.count(('copy-image', west)), 4)
            self.assertTrue({'ami-old-east', 'ami-old-west', 'ami-cpu-east', 'ami-cpu-west'} <= policy)
            stop_publish = False
            stop_narrow = True
            with redirect_stdout(StringIO()), self.assertRaisesRegex(aws_target.AwsUnavailable, 'removing the old permission'):
                _ = subject.gate_up(approve_resources=True)
            self.assertEqual([row['cpu_image'] for row in ledger.rows(remote.read_record(manifest), 'regions')],
                             ['ami-cpu-east', 'ami-cpu-west'])
            stop_narrow = False
            self.set_clock(self.now + 1)
            with redirect_stdout(StringIO()) as output:
                self.assertTrue(subject.gate_up(approve_resources=True))
        self.assertEqual(output.getvalue().splitlines()[-3:], [
            f'CPU gate image: {east}: available', f'CPU gate image: {west}: available',
            'CPU gate images: 2 of 2 regions',
        ])
        self.assertIn(f'{west}: 0.500000 USD per month', output.getvalue())
        self.assertLess(max(i for i, call in enumerate(first_copy) if call[0] == 'get-products'),
                        first_copy.index(('copy-image', west)))
        changes = next(command for command in reversed(commands) if 'create-change-set' in command)
        parameters = {ledger.text(row, 'ParameterKey'): row.get('ParameterValue') for row in ledger.rows({
            'rows': json.loads(changes[changes.index('--parameters') + 1])}, 'rows')}
        self.assertEqual(parameters['GateRegionImages'], ','.join((
            f'arn:aws:ec2:{west}::image/ami-official-west', f'arn:aws:ec2:{east}::image/ami-cpu-east',
            f'arn:aws:ec2:{west}::image/ami-cpu-west')))
        self.assertEqual([row['image'] for row in ledger.rows(remote.read_record(manifest), 'regions')],
                         [settings.ami_id, 'ami-official-west'])
        self.assertEqual(set(remote.read_record(images)), {f'{east}:ami-cpu-east', f'{west}:ami-cpu-east', f'{west}:ami-fixture'})
        for suffix in ('east', 'west'):
            self.assertLess(deleted.index(f'ami-old-{suffix}'), deleted.index(f'snap-old-{suffix}'))
        self.assertEqual(set(deleted), {'ami-failed', 'snap-failed', 'ami-old-east', 'snap-old-east', 'ami-old-west', 'snap-old-west'})
        self.assertFalse(planned.keys() & costs().keys())

        configuration = conf.read(self.settings)

        def scaler_read(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            region, operation = arguments[4], arguments[6]
            suffix = 'east' if region == east else 'west'
            self.assertEqual(tuple(arguments[1:4]), ('--profile', configuration.text('credentials_profile'), '--region'))
            self.assertIn(region, (east, west))
            reply: dict[str, object]
            if operation == 'describe-images':
                if arguments[10].startswith('Name=tag:'):
                    reply = {'Images': []}
                else:
                    self.assertEqual(arguments[10], f'Name=image-id,Values=ami-cpu-{suffix}')
                    reply = {'Images': [{'ImageId': f'ami-cpu-{suffix}', 'Name': name, 'State': 'available',
                                        'CreationDate': '2026-01-01T10:00:00Z',
                                        'BlockDeviceMappings': [{'Ebs': {'SnapshotId': f'snap-cpu-{suffix}'}}]}]}
            else:
                self.assertEqual(operation, 'describe-snapshots')
                self.assertEqual(arguments[10], f'snap-cpu-{suffix}')
                reply = {'Snapshots': [{'SnapshotId': f'snap-cpu-{suffix}', 'State': 'completed',
                                        'StorageTier': 'standard', 'FullSnapshotSizeInBytes': 10 * 2**30}]}
            return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

        scaler = aws_target.AwsCli(configuration.text('credentials_profile'), east, 1, scaler_read)
        storage = aws_page.image_storage(self.state, self.now, (east, west), configuration, scaler)
        self.assertEqual(storage['errors'], [])
        self.assertEqual([(row['region'], row['name'], row['replaced']) for row in storage['rows']],
                         [(east, 'claude_commands', False), (west, 'claude_commands', False)])
        self.assertTrue(all(row['costs']['month'] is not None for row in storage['rows']))

        with (self.subTest(action='remove-images then up'), mock.patch.object(subject, '_api', return_value=api),
              redirect_stdout(StringIO())):
            self.set_clock(self.now + 1)
            self.assertTrue(subject.remove_images(approve_destroy=True))
            self.assertIn('ami-cpu-west', policy)
            self.assertEqual(ledger.rows(remote.read_record(manifest), 'regions')[1]['cpu_image'], 'ami-cpu-west')
            self.assertEqual(costs()[west_cost], Decimal('0.50'))
            saved = remote.read_record(images)
            saved[f'{west}:ami-orphan-source'] = {'region': west, 'cpu_gate': True,
                                                  'copy_token': orphan_token, 'release': old_release}
            omitted = 'us-west-1'
            omitted_copy = {'region': omitted, 'cpu_gate': True, 'image': 'ami-omitted',
                            'release': omitted_release, 'snapshots': ['snap-omitted']}
            saved[f'{omitted}:ami-omitted'] = omitted_copy
            write_text_atomic(images, json.dumps(saved))
            attempts[orphan_token] = 'ami-orphan'
            self.set_clock(self.now + 1)
            self.assertFalse(subject.gate_up(approve_resources=True))
            self.assertEqual(policy, {'ami-official-west'})
            self.assertEqual([row['image'] for row in ledger.rows(remote.read_record(manifest), 'regions')],
                             [settings.ami_id, 'ami-official-west'])
            retained = remote.read_record(images)
            self.assertEqual(set(retained), {f'{west}:ami-fixture', f'{omitted}:ami-omitted'})
            self.assertEqual(retained[f'{omitted}:ami-omitted'], omitted_copy)
            self.assertFalse({'ami-omitted', 'snap-omitted'} & set(deleted))
            self.assertTrue({'ami-cpu-east', 'snap-cpu-east', 'ami-cpu-west', 'snap-cpu-west'} <= set(deleted))
            self.assertLess(deleted.index('ami-orphan'), deleted.index('snap-orphan'))
            self.assertNotIn(west_cost, costs())

    def test_cpu_gate_image_recovers_or_removes_an_interrupted_upload_and_registration(self) -> None:
        subject, commands = self.gate_fixture()
        result, name, tools = self.cpu_gate_artifact()
        settings = aws_config.read_deployment_settings(self.settings)
        records = self.state / 'regional-images.json'
        snapshots: dict[str, str] = {}
        image: dict[str, object] = {}
        uploads: list[str] = []
        submitted: set[str] = set()
        registrations: list[str] = []
        work_folders: list[Path] = []
        stop = ''

        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            args = list(arguments)
            reply: dict[str, object] = {}
            if args[0] == 'nix':
                if 'convert' in args:
                    raw = Path(args[-1])
                    self.assertEqual(raw.parent.parent, self.root.resolve() / 'build/claude/.aws')
                    self.assertFalse(raw.is_relative_to(subject.output))
                    work_folders.append(raw.parent)
                    _ = raw.write_bytes(b'fixture raw image')
                stdout = '/nix/store/coldsnap\n' if 'build' in args else ''
                return subprocess.CompletedProcess(args, 0, stdout, '')
            if args[0].endswith('/bin/coldsnap'):
                self.assertEqual(Path(args[-1]).read_bytes(), b'fixture raw image')
                self.assertEqual(args[args.index('--description') + 1], name)
                self.assertIn(f'us-east-2:upload:{name}', remote.read_record(records))
                snapshot = f'snap-{len(uploads) + 1:08x}'
                uploads.append(snapshot)
                snapshots[snapshot] = 'pending'
                if stop == 'upload reply':
                    raise subprocess.TimeoutExpired('coldsnap', 1)
                submitted.add(snapshot)
                return subprocess.CompletedProcess(args, 0, snapshot + '\n', '')
            operation = args[args.index('--region') + 3]
            commands.append(args)
            if operation == 'get-caller-identity':
                reply = {'Account': 'fixture-account'}
            elif operation == 'describe-images':
                reply = {'Images': [image] if image else []}
            elif operation == 'describe-snapshots':
                if '--snapshot-ids' in args:
                    snapshot = args[args.index('--snapshot-ids') + 1]
                    reply = {'Snapshots': [{'SnapshotId': snapshot, 'State': snapshots[snapshot],
                                            'FullSnapshotSizeInBytes': 2**30, 'StorageTier': 'standard'}]}
                else:
                    self.assertIn('Name=description,Values=' + name, args)
                    reply = {'Snapshots': [{'SnapshotId': snapshot, 'State': state}
                                           for snapshot, state in snapshots.items()]}
            elif operation == 'get-products':
                reply = self.cpu_snapshot_quote(settings.region, '0.043')
            elif operation == 'wait' and 'snapshot-completed' in args:
                snapshot = args[args.index('--snapshot-ids') + 1]
                self.assertIn(snapshot, submitted)
                if stop == 'snapshot waiter':
                    return subprocess.CompletedProcess(args, 1, '', stop)
                snapshots[snapshot] = 'completed'
            elif operation == 'register-image':
                mount = args[args.index('--block-device-mappings') + 1]
                snapshot = next(snapshot for snapshot, state in snapshots.items() if state == 'completed')
                self.assertIn(f'SnapshotId={snapshot}', mount)
                registrations.append(snapshot)
                image.update(ImageId='ami-cpu-home', Name=name, Description=deploy.cpu_gate_image_description(tools),
                             OwnerId='fixture-account', State='pending', Architecture='x86_64',
                             VirtualizationType='hvm', RootDeviceName=settings.root_device_name,
                             BlockDeviceMappings=[{'DeviceName': settings.root_device_name,
                                                   'Ebs': {'SnapshotId': snapshot}}])
                if stop == 'registration reply':
                    return subprocess.CompletedProcess(args, 1, '', stop)
                reply = {'ImageId': image['ImageId']}
            elif operation == 'wait' and 'image-available' in args:
                if stop == 'AMI waiter':
                    return subprocess.CompletedProcess(args, 1, '', stop)
                image['State'] = 'available'
            elif operation == 'deregister-image':
                self.assertEqual(args[args.index('--image-id') + 1], image['ImageId'])
                image.clear()
            elif operation == 'delete-snapshot':
                snapshot = args[args.index('--snapshot-id') + 1]
                self.assertFalse(image)
                del snapshots[snapshot]
            else:
                raise AssertionError(operation)
            return subprocess.CompletedProcess(args, 0, json.dumps(reply), '')

        api = aws_target.AwsCli('fixture', 'us-east-2', 1, execute=execute)
        subject.image_removal = teardown.ImageRemovalList(frozenset((name,)))
        with (mock.patch.object(subject, '_api', return_value=api),
              mock.patch.object(subject.admin, 'executor', return_value=execute),
              mock.patch.object(subject, 'execute', new=execute), redirect_stdout(StringIO())):
            for stop in ('upload reply', 'upload reply', 'snapshot waiter',
                         'registration reply', 'registration reply', 'AMI waiter'):
                with self.subTest(stop=stop, uploads=len(uploads)):
                    if stop == 'upload reply':
                        with self.assertRaises(subprocess.TimeoutExpired):
                            _ = subject.cpu_gate_image(result, approve_resources=True)
                        if len(uploads) == 1:
                            self.assertTrue(teardown.remove_regional_gates(api, self.state, subject.image_removal))
                            self.assertFalse(snapshots)
                    else:
                        with self.assertRaisesRegex(aws_target.AwsUnavailable, stop):
                            _ = subject.cpu_gate_image(result, approve_resources=True)
                        if stop == 'registration reply' and len(registrations) == 1:
                            self.assertTrue(teardown.remove_regional_gates(api, self.state, subject.image_removal))
                            self.assertFalse(image or snapshots)
                    self.assertFalse(any(folder.exists() for folder in work_folders))
            self.assertEqual(len(uploads), 4)
            self.assertEqual(registrations, uploads[-2:])
            self.assertEqual(snapshots, {uploads[-1]: 'completed'})
            self.assertEqual(remote.read_record(records)['us-east-2:ami-cpu-home'], {
                'region': 'us-east-2', 'image': 'ami-cpu-home', 'cpu_gate': True,
                'release': name, 'snapshots': uploads[-1:],
            })
            self.assertFalse((self.state / deploy.CPU_GATE_IMAGE_STATE).exists())
            stop = ''
            self.assertTrue(subject.cpu_gate_image(result, approve_resources=True))
            self.assertEqual(registrations, uploads[-2:])
            self.assertEqual(remote.read_record(self.state / deploy.CPU_GATE_IMAGE_STATE)['image'], 'ami-cpu-home')

    def test_failed_price_read_retries_and_keeps_the_deploy(self) -> None:
        subject, _commands = self.gate_fixture()
        pauses: list[float] = []
        subject.pause = pauses.append
        output = StringIO()
        with mock.patch.object(deploy, 'read_price_snapshot', return_value=1) as fill, redirect_stdout(output):
            self.assertFalse(subject.gate_up(approve_resources=True))
        configuration = conf.read(self.settings)
        attempts = configuration.whole('deploy_price_fill_attempts')
        self.assertEqual(fill.call_count, attempts)
        self.assertEqual(pauses, [configuration.number('deploy_price_fill_pause_s')] * (attempts - 1))
        self.assertIn('the Spot price read failed', output.getvalue())

    def test_price_read_error_names_its_reason_and_keeps_the_deploy(self) -> None:
        subject, _commands = self.gate_fixture()
        output = StringIO()
        with mock.patch.object(deploy, 'read_price_snapshot', side_effect=OSError('fixture lock refusal')), redirect_stdout(output):
            self.assertFalse(subject.gate_up(approve_resources=True))
        self.assertIn('the Spot price read did not run: OSError: fixture lock refusal', output.getvalue())
        self.assertIn('the Spot price read failed', output.getvalue())

    def test_gate_up_selects_the_source_pack_only_after_setup_passes(self) -> None:
        subject, _commands = self.gate_fixture(cpu_images=True)
        path = self.state / 'gate-deployment.json'
        cloud_gate.save(path, {'source_tool_paths': ['/nix/store/' + 'b' * 32 + '-previous']})

        def setup(*_args: object, **_options: object) -> bool:
            saved = remote.read_record(path)
            self.assertEqual(ledger.rows(saved, 'regions')[0]['cpu_image'], 'ami-fixture-cpu')
            self.assertNotIn('source_tool_paths', saved)
            return True

        with mock.patch.object(subject, '_probe_gate_gpu', side_effect=setup), redirect_stdout(StringIO()):
            self.assertTrue(subject.gate_up(approve_resources=True))
        self.assertEqual(remote.read_record(path)['source_tool_paths'], ['/nix/store/' + 'a' * 32 + '-fixture'])

    def test_gate_up_keeps_the_new_manifest_without_paths_when_setup_fails(self) -> None:
        subject, _commands = self.gate_fixture(cpu_images=True, probe_faults={'list-objects-v2': '403'})
        path = self.state / 'gate-deployment.json'
        cloud_gate.save(path, {'revision': 'old', 'source_tool_paths': ['/nix/store/' + 'b' * 32 + '-previous']})
        with redirect_stdout(StringIO()):
            self.assertFalse(subject.gate_up(approve_resources=True))
        saved = remote.read_record(path)
        self.assertEqual(saved['revision'], 'fixture-revision')
        self.assertEqual(ledger.rows(saved, 'regions')[0]['cpu_image'], 'ami-fixture-cpu')
        self.assertNotIn('source_tool_paths', saved)

    def test_gate_up_keeps_the_previous_manifest_when_tool_preparation_refuses(self) -> None:
        subject, commands = self.gate_fixture()
        path = self.state / 'gate-deployment.json'
        write_text_atomic(path, json.dumps({'source_tool_paths': ['/nix/store/' + 'b' * 32 + '-previous']}, indent=2))
        before = path.read_bytes()
        with (mock.patch.object(gate_source, 'prepare_tools', side_effect=gate_source.GateToolsUnavailable('fixture')),
              self.assertRaises(gate_source.GateToolsUnavailable), redirect_stdout(StringIO())):
            _ = subject.gate_up(approve_resources=True)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(commands, [])

    def test_gate_up_records_regional_stack_after_home_stack(self) -> None:
        subject, commands = self.gate_fixture()
        text_setting(self.root / 'cloud_gate.conf', 'regions', 'us-east-2 us-west-2')
        write_text_atomic(self.state / 'gate-deployment.json', json.dumps({
            'source_tool_paths': ['/nix/store/' + 'b' * 32 + '-previous'],
        }))
        west: dict[str, object] = {'region': 'us-west-2', 'image': 'ami-west', 'subnets': [],
            'template': 'lt-west', 'version': '1', 'security_group': 'sg-west', 'stack': 'fixture-west'}
        network = deploy.RegionalNetwork('us-west-2', 'vpc-fixture-west', [], 'ami-west')
        def regional(_api: aws_target.AwsCli, _settings: aws_config.DeploymentSettings, _home: dict[str, str],
                     _parameters: dict[str, str], given: deploy.RegionalNetwork,
                     _digests: deploy.RegionalStackDigests) -> dict[str, object]:
            self.assertTrue(any('execute-change-set' in command for command in commands))
            self.assertEqual(given, network)
            return west
        with mock.patch.object(subject, 'regional_network', return_value=network), \
                mock.patch.object(subject, 'regional_gate_stack', side_effect=regional):
            self.assertFalse(subject.gate_up(approve_resources=True))
        change_set = next(command for command in commands if 'create-change-set' in command)
        passed = {ledger.text(row, 'ParameterKey'): row for row in
                  ledger.rows({'rows': json.loads(change_set[change_set.index('--parameters') + 1])}, 'rows')}
        known = ledger.mapping(ledger.mapping(cast(object, json.loads(deploy.TEMPLATE.read_text())))['Parameters'])
        self.assertEqual(set(passed) - set(known), set())
        self.assertNotIn('GateSubnets', passed)
        vpcs = ledger.text(passed['GateVpcs'], 'ParameterValue').split(',')
        self.assertEqual([vpc.split(':')[3] for vpc in vpcs], ['us-east-2', 'us-west-2'])
        self.assertTrue(vpcs[1].endswith(':vpc/vpc-fixture-west'))
        self.assertTrue(ledger.text(passed['GateRegionImages'], 'ParameterValue').endswith(':ec2:us-west-2::image/ami-west'))
        saved = remote.read_record(self.state / 'gate-deployment.json')
        cast(mock.Mock, gate_source.prepare_tools).assert_called_once_with(
            'fixture-revision', list(cloud_gate.settings().words('packages')))
        self.assertNotIn('source_tool_paths', saved)
        self.assertEqual([row['region'] for row in ledger.rows(saved, 'regions')], ['us-east-2', 'us-west-2'])
        self.assertEqual(ledger.rows(saved, 'regions')[1], west)
        self.assertEqual(saved['instance_types'], ['m7a.8xlarge', 'm7a.4xlarge'])

    def test_gate_up_deploys_regions_without_digests_and_reads_live_outputs_on_skip(self) -> None:
        stacks = {region: {'StackStatus': 'UPDATE_COMPLETE'} for region in ('us-west-2', 'eu-north-1')}
        subject, commands = self.gate_fixture(regional_stacks=stacks)
        text_setting(self.root / 'cloud_gate.conf', 'regions', 'us-east-2 ' + ' '.join(stacks))
        settings = aws_config.read_deployment_settings(self.settings)
        names = {region: settings.stack_name + '-gates-' + region for region in stacks}
        write_text_atomic(self.state / 'regional-stacks.json', json.dumps(names))

        def network(_api: aws_target.AwsCli, _settings: aws_config.DeploymentSettings, region: str) -> deploy.RegionalNetwork:
            return deploy.RegionalNetwork(region, 'fixture-vpc', [], 'fixture-image')

        with mock.patch.object(subject, 'regional_network', side_effect=network), redirect_stdout(StringIO()) as output:
            self.assertFalse(subject.gate_up(approve_resources=True))
            self.assertEqual([command[command.index('--stack-name') + 1] for command in commands if 'deploy' in command],
                             list(names.values()))
            digests = remote.read_record(self.state / 'regional-stack-digests.json')
            self.assertEqual(set(digests), set(stacks))
            for region, stack in stacks.items():
                entry = ledger.mapping(digests[region])
                self.assertRegex(ledger.text(entry, 'digest'), r'^[0-9a-f]{64}$')
                self.assertEqual(entry['StackId'], stack['StackId'])
                self.assertEqual(entry['LastUpdatedTime'], stack['LastUpdatedTime'])
            self.assertEqual(remote.read_record(self.state / 'regional-stacks.json'), names)
            commands.clear()
            _ = output.seek(0)
            _ = output.truncate()
            for stack in stacks.values():
                stack['launch_version'] = '2'
            self.assertFalse(subject.gate_up(approve_resources=True))

        self.assertFalse(any('deploy' in command for command in commands))
        for name in names.values():
            self.assertEqual(sum('describe-stacks' in command and name in command for command in commands), 1)
        regions = ledger.rows(remote.read_record(self.state / 'gate-deployment.json'), 'regions')
        self.assertEqual([row['version'] for row in regions[1:]], ['2', '2'])
        for region in stacks:
            self.assertEqual(output.getvalue().count(f'cloud-gate: {region}: gate stack is up to date'), 1)
            self.assertRegex(output.getvalue(), rf'cloud-gate: {region}: updating the gate stack done in \d+ s')
        timings = ledger.mapping(remote.read_record(self.state / 'gate-region-times.json')['seconds'])
        self.assertEqual(set(ledger.mapping(timings['stack'])), set(stacks))

    def test_gate_up_deploys_only_regions_whose_inputs_change(self) -> None:
        stacks: dict[str, dict[str, str]] = {'us-west-2': {}, 'eu-north-1': {}}
        subject, commands = self.gate_fixture('GateGpuTrialScalerPolicy', regional_stacks=stacks)
        text_setting(self.root / 'cloud_gate.conf', 'regions', 'us-east-2 ' + ' '.join(stacks))
        images = {region: 'fixture-image' for region in stacks}
        template = self.root / 'cloudformation.json'
        source = deploy.TEMPLATE.read_text()
        write_text_atomic(template, source)

        def network(_api: aws_target.AwsCli, _settings: aws_config.DeploymentSettings, region: str) -> deploy.RegionalNetwork:
            return deploy.RegionalNetwork(region, 'fixture-vpc', [], images[region])

        def deployed() -> list[str]:
            return [command[command.index('--region') + 1] for command in commands if 'deploy' in command]

        with (mock.patch.object(subject, 'regional_network', side_effect=network),
              mock.patch.object(deploy, 'TEMPLATE', template), redirect_stdout(StringIO())):
            self.assertFalse(subject.gate_up(approve_resources=True))
            self.assertEqual(deployed(), list(stacks))

            commands.clear()
            home_change = source.replace('                "ec2:DescribeInstanceTypes",\n', '', 1)
            self.assertNotEqual(home_change, source)
            write_text_atomic(template, home_change)
            self.assertFalse(subject.gate_up(approve_resources=True))
            self.assertTrue(any('execute-change-set' in command for command in commands))
            self.assertEqual(deployed(), [])

            commands.clear()
            images['us-west-2'] = 'fixture-new-image'
            self.assertFalse(subject.gate_up(approve_resources=True))
            self.assertEqual(deployed(), ['us-west-2'])
            self.assertIn('GateImage=fixture-new-image', next(command for command in commands if 'deploy' in command))

            commands.clear()
            regional_change = home_change.replace('"GateExpiryFunction": {',
                '"GateExpiryFunction": {"Metadata": {"Fixture": "regional change"},', 1)
            self.assertNotEqual(regional_change, home_change)
            write_text_atomic(template, regional_change)
            self.assertFalse(subject.gate_up(approve_resources=True))
            self.assertEqual(deployed(), list(stacks))

    def test_gate_up_redeploys_when_the_stack_is_missing_or_ineligible(self) -> None:
        region = 'us-west-2'
        stack: dict[str, str] = {}
        subject, commands = self.gate_fixture(regional_stacks={region: stack})
        text_setting(self.root / 'cloud_gate.conf', 'regions', 'us-east-2 ' + region)
        network = deploy.RegionalNetwork(region, 'fixture-vpc', [], 'fixture-image')
        with mock.patch.object(subject, 'regional_network', return_value=network), redirect_stdout(StringIO()):
            self.assertFalse(subject.gate_up(approve_resources=True))
            for status in ('UPDATE_ROLLBACK_COMPLETE', 'UPDATE_IN_PROGRESS', ''):
                with self.subTest(status=status):
                    stack['StackStatus'] = status
                    commands.clear()
                    self.assertFalse(subject.gate_up(approve_resources=True))
                    self.assertEqual(sum('deploy' in command for command in commands), 1)

    def test_gate_up_redeploys_when_the_stack_id_or_update_time_changes(self) -> None:
        region = 'us-west-2'
        stack = {'StackStatus': 'UPDATE_COMPLETE'}
        subject, commands = self.gate_fixture(regional_stacks={region: stack})
        text_setting(self.root / 'cloud_gate.conf', 'regions', 'us-east-2 ' + region)
        network = deploy.RegionalNetwork(region, 'fixture-vpc', [], 'fixture-image')
        path = self.state / 'regional-stack-digests.json'
        with mock.patch.object(subject, 'regional_network', return_value=network), redirect_stdout(StringIO()):
            self.assertFalse(subject.gate_up(approve_resources=True))
            previous = ledger.mapping(remote.read_record(path)[region])
            for key, value in (('StackId', 'fixture-replaced-stack'), ('LastUpdatedTime', '2026-01-16T12:00:00Z')):
                with self.subTest(key=key):
                    stack[key] = value
                    commands.clear()
                    self.assertFalse(subject.gate_up(approve_resources=True))
                    self.assertEqual(sum('deploy' in command for command in commands), 1)
                    saved = ledger.mapping(remote.read_record(path)[region])
                    self.assertEqual(saved, {**previous, key: value})
                    previous = saved
            commands.clear()
            self.assertFalse(subject.gate_up(approve_resources=True))
            self.assertFalse(any('deploy' in command for command in commands))

    def test_gate_up_warns_once_and_deploys_all_regions_when_the_digest_file_is_unusable(self) -> None:
        stacks: dict[str, dict[str, str]] = {'us-west-2': {}, 'eu-north-1': {}}
        subject, commands = self.gate_fixture(regional_stacks=stacks)
        text_setting(self.root / 'cloud_gate.conf', 'regions', 'us-east-2 ' + ' '.join(stacks))
        path = self.state / 'regional-stack-digests.json'

        def network(_api: aws_target.AwsCli, _settings: aws_config.DeploymentSettings, region: str) -> deploy.RegionalNetwork:
            return deploy.RegionalNetwork(region, 'fixture-vpc', [], 'fixture-image')

        with mock.patch.object(subject, 'regional_network', side_effect=network), redirect_stdout(StringIO()):
            self.assertFalse(subject.gate_up(approve_resources=True))
            partly_invalid = remote.read_record(path)
            partly_invalid['eu-north-1'] = {'digest': 'broken'}
            for contents in (json.dumps(partly_invalid), '', '[]', None):
                with self.subTest(contents=contents):
                    if contents is None:
                        path.unlink()
                        path.mkdir()
                    else:
                        write_text_atomic(path, contents)
                    commands.clear()
                    with redirect_stdout(StringIO()) as output:
                        self.assertFalse(subject.gate_up(approve_resources=True))
                    deployed = [command[command.index('--region') + 1] for command in commands if 'deploy' in command]
                    self.assertEqual(deployed, list(stacks))
                    self.assertEqual(output.getvalue().count('regional-stack-digests.json'), 1)
                    if contents is not None:
                        self.assertEqual(set(remote.read_record(path)), set(stacks))

    def test_gate_up_prints_regional_progress_and_uses_saved_times(self) -> None:
        subject, _commands = self.gate_fixture()
        regions = ('us-west-2', 'eu-north-1')
        text_setting(self.root / 'cloud_gate.conf', 'regions', 'us-east-2 ' + ' '.join(regions))
        clock = [0.0]
        path = self.state / 'gate-region-times.json'
        network_action = 'checking the network and image'
        stack_action = 'updating the gate stack'
        network_seconds = (2, 4)
        stack_seconds = (160, 170)
        output = StringIO()

        def completed(key: str, action: str, region: str, durations: tuple[int, int]) -> None:
            index = regions.index(region)
            self.assertIn(f'cloud-gate: {region}: {action} ({index + 1} of 2)', output.getvalue())
            if index:
                saved = ledger.mapping(remote.read_record(path)['seconds'])
                self.assertEqual(ledger.mapping(saved[key])[regions[0]], durations[0])
            clock[0] += durations[index]

        def network(_api: aws_target.AwsCli, _settings: aws_config.DeploymentSettings, region: str) -> deploy.RegionalNetwork:
            completed('network', network_action, region, network_seconds)
            return deploy.RegionalNetwork(region, 'fixture-vpc', [], 'fixture-image')

        def stack(_api: aws_target.AwsCli, _settings: aws_config.DeploymentSettings, _home: dict[str, str],
                  _parameters: dict[str, str], given: deploy.RegionalNetwork,
                  _digests: deploy.RegionalStackDigests) -> dict[str, object]:
            completed('stack', stack_action, given.region, stack_seconds)
            return {'region': given.region}

        for run in range(2):
            output = StringIO()
            with (mock.patch.object(subject, 'regional_network', side_effect=network),
                    mock.patch.object(subject, 'regional_gate_stack', side_effect=stack),
                    mock.patch.object(time, 'monotonic', side_effect=lambda: clock[0]), redirect_stdout(output)):
                self.assertFalse(subject.gate_up(approve_resources=True))
            lines = output.getvalue().splitlines()
            previous = -1
            for action, durations, total in ((network_action, network_seconds, 6), (stack_action, stack_seconds, 330)):
                estimate = f'expected total {total} s from saved regional times' if run else 'expected total is not yet measured'
                expected = [f'cloud-gate: {action} in 2 regions: {estimate}']
                for index, region in enumerate(regions):
                    expected.extend((f'cloud-gate: {region}: {action} ({index + 1} of 2)',
                                     f'cloud-gate: {region}: {action} done in {durations[index]} s'))
                for line in expected:
                    position = lines.index(line)
                    self.assertGreater(position, previous)
                    previous = position
            self.assertEqual(remote.read_record(path), {'version': 1, 'seconds': {
                'network': dict(zip(regions, network_seconds)), 'stack': dict(zip(regions, stack_seconds))}})
            network_seconds = (3, 5)
            stack_seconds = (150, 180)

    def test_regional_time_estimate_uses_the_median_for_an_unmeasured_region(self) -> None:
        path = self.state / 'gate-region-times.json'
        _ = path.write_text('{"version": 1, "seconds": {"stack": {"us-west-2": 120, "eu-north-1": 180}}}')
        timings = deploy.GateRegionTimings.read(self.state)
        output = StringIO()
        with redirect_stdout(output):
            timings.announce(deploy.GateRegionOperation.STACK, ('us-west-2', 'eu-north-1', 'us-east-1'))
        self.assertEqual(output.getvalue(),
                         'cloud-gate: updating the gate stack in 3 regions: expected total 450 s from saved regional times\n')

    def test_invalid_regional_times_do_not_supply_an_estimate(self) -> None:
        path = self.state / 'gate-region-times.json'
        for contents in ('{', '{}', '{"version": 2}',
                         '{"version": 1, "seconds": {"stack": {"us-west-2": -1}}}',
                         '{"version": 1, "seconds": {"stack": {"us-west-2": true}}}',
                         '{"version": 1, "seconds": {"stack": {"us-west-2": NaN}}}'):
            with self.subTest(contents=contents):
                _ = path.write_text(contents)
                with redirect_stdout(StringIO()) as output:
                    deploy.GateRegionTimings.read(self.state).announce(deploy.GateRegionOperation.STACK, ('us-west-2',))
                self.assertEqual(output.getvalue(),
                    'cloud-gate: updating the gate stack in 1 regions: expected total is not yet measured\n')

    def test_regional_time_overflow_does_not_supply_an_estimate(self) -> None:
        path = self.state / 'gate-region-times.json'
        _ = path.write_text(json.dumps({'version': 1, 'seconds': {'stack': {'us-west-2': 10**400}}}))
        with redirect_stdout(StringIO()) as output:
            deploy.GateRegionTimings.read(self.state).announce(deploy.GateRegionOperation.STACK, ('us-west-2',))
        self.assertEqual(output.getvalue(),
            'cloud-gate: updating the gate stack in 1 regions: expected total is not yet measured\n')

    def test_gate_up_warns_and_continues_when_it_cannot_write_regional_times(self) -> None:
        subject, _commands = self.gate_fixture()
        subject.image_removal = teardown.ImageRemovalList(frozenset(('old-cpu-image',)))
        text_setting(self.root / 'cloud_gate.conf', 'regions', 'us-east-2 us-west-2')
        (self.state / 'gate-region-times.json').mkdir()
        images = self.state / 'regional-images.json'
        saved = {'us-west-2:ami-old': {'region': 'us-west-2', 'image': 'ami-old', 'release': 'old-cpu-image',
                                       'cpu_gate': True, 'snapshots': ['snap-old']}}
        write_text_atomic(images, json.dumps(saved))
        network = deploy.RegionalNetwork('us-west-2', 'fixture-vpc', [], 'fixture-image')
        with (mock.patch.object(subject, 'regional_network', return_value=network),
                mock.patch.object(subject, 'regional_gate_stack', return_value={'region': network.region}),
                redirect_stdout(StringIO()) as output):
            self.assertFalse(subject.gate_up(approve_resources=True))
        warnings = [line for line in output.getvalue().splitlines() if 'warning:' in line]
        self.assertEqual(warnings, ['cloud-gate: warning: could not write gate-region-times.json'] * 2)
        manifest = remote.read_record(self.state / 'gate-deployment.json')
        self.assertEqual([row['region'] for row in ledger.rows(manifest, 'regions')], ['us-east-2', 'us-west-2'])
        self.assertEqual(remote.read_record(images), saved)

    def test_gate_up_saves_each_successful_region_before_a_later_region_fails(self) -> None:
        subject, _commands = self.gate_fixture()
        text_setting(self.root / 'cloud_gate.conf', 'regions', 'us-east-2 us-west-2 eu-north-1')
        def network(_api: aws_target.AwsCli, _settings: aws_config.DeploymentSettings, region: str) -> deploy.RegionalNetwork:
            return deploy.RegionalNetwork(region, 'fixture-vpc', [], 'fixture-image')
        def stack(_api: aws_target.AwsCli, _settings: aws_config.DeploymentSettings, _home: dict[str, str],
                  _parameters: dict[str, str], given: deploy.RegionalNetwork,
                  _digests: deploy.RegionalStackDigests) -> dict[str, object]:
            self.assertNotIn('source_tool_paths', remote.read_record(self.state / 'gate-deployment.json'))
            if given.region == 'eu-north-1':
                raise aws_target.AwsUnavailable('fixture regional failure')
            return {'region': given.region}
        with (mock.patch.object(subject, 'regional_network', side_effect=network),
                mock.patch.object(subject, 'regional_gate_stack', side_effect=stack), redirect_stdout(StringIO())):
            with self.assertRaisesRegex(aws_target.AwsUnavailable, 'fixture regional failure'):
                _ = subject.gate_up(approve_resources=True)
        saved = ledger.mapping(remote.read_record(self.state / 'gate-region-times.json')['seconds'])
        self.assertEqual(set(ledger.mapping(saved['network'])), {'us-west-2', 'eu-north-1'})
        self.assertEqual(set(ledger.mapping(saved['stack'])), {'us-west-2'})
        manifest = remote.read_record(self.state / 'gate-deployment.json')
        self.assertNotIn('source_tool_paths', manifest)
        self.assertEqual([row['region'] for row in ledger.rows(manifest, 'regions')], ['us-east-2', 'us-west-2'])

    def test_prices_lists_all_region_type_zone_combinations_without_ids(self) -> None:
        subject = self.deployment()
        text_setting(self.settings, 'region', 'us-east-2')
        text_setting(self.settings, 'availability_zone', 'us-east-2a')
        text_setting(self.root / 'cloud_gate.conf', 'regions', 'us-east-2')
        text_setting(self.root / 'cloud_gate.conf', 'spot_candidate_regions', 'us-west-2 us-east-1 us-east-2 us-west-2')
        gpu_types = ('g6.xlarge', 'g4dn.xlarge', 'g4ad.xlarge', 'g5.xlarge')
        # The fixture names its own types, so a tuned live value never changes this test.
        text_setting(self.root / 'cloud_gate.conf', 'machines', 'm7a.8xlarge cpu 32')
        text_setting(self.root / 'cloud_gate.conf', 'test_machines', machine_entries(gpu_types, 'gpu'))
        price_regions: list[str] = []
        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            args = list(arguments)
            region = args[args.index('--region') + 1]
            if 'get-service-quota' in args:
                code = args[args.index('--quota-code') + 1]
                self.assertIn(code, ('L-34B43A08', 'L-3819A6DF'))
                reply: dict[str, object] = {'Quota': {'Value': 48 if code == 'L-3819A6DF' else 128}}
            elif 'describe-availability-zones' in args:
                reply = {'AvailabilityZones': [{'ZoneName': region + 'a'}]}
            else:
                self.assertIn('describe-spot-price-history', args)
                price_regions.append(region)
                sizes = args[args.index('--instance-types') + 1:args.index('--product-descriptions')]
                self.assertTrue(set(gpu_types).issubset(sizes))
                self.assertEqual(len(sizes), len(set(sizes)))
                reply = {'SpotPriceHistory': [
                    {'InstanceType': size, 'AvailabilityZone': region + 'a', 'SpotPrice': '.25', 'Timestamp': '2026-01-15T00:00:00Z'}
                    for size in ('m7a.8xlarge', *gpu_types)]}
            return subprocess.CompletedProcess(args, 0, json.dumps(reply), '')
        with (mock.patch.object(subject, '_api', return_value=aws_target.AwsCli('fixture', 'us-east-2', 1, execute=execute)),
              redirect_stdout(StringIO()) as output):
            subject.prices()
        lines = output.getvalue().splitlines()
        self.assertEqual(price_regions, ['us-east-2', 'us-west-2', 'us-east-1'])
        self.assertIn('us-east-2 m7a.8xlarge us-east-2a 0.25', lines)
        for region in ('us-east-2', 'us-west-2', 'us-east-1'):
            self.assertIn(f'{region}: Spot quota 128 vCPUs', lines)
            self.assertEqual(lines[lines.index(f'{region}: Spot quota 128 vCPUs') + 1],
                             f'{region}: G and VT Spot quota 48 vCPUs')
            for size in ('r7a.8xlarge', 'm8a.8xlarge', 'c8a.8xlarge'):
                self.assertIn(f'{region} {size} {region}a unavailable', lines)
            for size in gpu_types:
                self.assertIn(f'{region} {size} {region}a 0.25', lines)
        self.assertTrue(all('ami-' not in line and 'arn:' not in line for line in lines))

    def test_prices_and_up_report_regional_quotas_through_the_admin_executor(self) -> None:
        cases: tuple[tuple[str, dict[str, int | str], int], ...] = (
            ('m7a.4xlarge m7a.8xlarge', {'us-east-1': 32}, 32),
            ('m7a.4xlarge m7a.8xlarge', {'us-east-1': 16}, 32),
            ('m7a.4xlarge m7a.8xlarge', {'us-east-1': 'AccessDenied: fixture-admin-secret'}, 32),
            ('m7a.4xlarge m7a.8xlarge', {'us-east-1': 64, 'us-west-2': 32}, 32),
            ('m7a.4xlarge m7a.8xlarge', {'us-east-1': 'AccessDenied: fixture-admin-secret', 'us-west-2': 64}, 32),
            ('m7a.4xlarge m7a.8xlarge', {'us-east-1': 'timeout', 'us-west-2': 32}, 32),
            ('m7a.xlarge', {'us-east-1': 2, 'us-west-2': 4}, 4),
            ('m7a.large', {'us-east-1': 1, 'us-west-2': 2}, 2),
            ('m7a.large m7a.8xlarge m7a.xlarge', {'us-east-1': 16, 'us-west-2': 32}, 32))
        for command in ('prices',):
            for instance_types, quotas, largest in cases:
                with self.subTest(command=command, quotas=quotas, instance_types=instance_types):
                    gates = self.root / 'cloud_gate.conf'
                    text_setting(gates, 'regions', ' '.join(quotas))
                    text_setting(gates, 'spot_candidate_regions', ' '.join(quotas))
                    text_setting(gates, 'machines', machine_entries(instance_types.split()))
                    subject = self.deployment()
                    subject.admin.credentials = subject.admin.get()
                    calls: list[tuple[str, str]] = []
                    execute = subject.execute

                    def quota_execute(arguments: Sequence[str], *, capture_output: bool, text: bool,
                                      timeout: float, check: bool,
                                      env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
                        region = arguments[arguments.index('--region') + 1] if '--region' in arguments else ''
                        if 'get-service-quota' in arguments:
                            code = arguments[arguments.index('--quota-code') + 1]
                            self.assertNotIn('--profile', arguments)
                            self.assertIsNotNone(env)
                            self.assertEqual(cast(dict[str, str], env)['AWS_ACCESS_KEY_ID'], 'fixture-admin-id')
                            self.assertEqual(cast(dict[str, str], env)['AWS_SECRET_ACCESS_KEY'], 'fixture-admin-secret')
                            self.assertEqual(list(arguments[arguments.index('service-quotas'):]),
                                ['service-quotas', 'get-service-quota', '--service-code', 'ec2',
                                 '--quota-code', code, '--output', 'json'])
                            calls.append((region, code))
                            if code == 'L-3819A6DF':
                                return subprocess.CompletedProcess(arguments, 0, json.dumps({'Quota': {'Value': 48}}), '')
                            self.assertEqual(code, 'L-34B43A08')
                            quota = quotas[region]
                            if quota == 'timeout':
                                raise subprocess.TimeoutExpired('fixture-admin-secret', timeout)
                            return subprocess.CompletedProcess(arguments, 1 if isinstance(quota, str) else 0,
                                '' if isinstance(quota, str) else json.dumps({'Quota': {'Value': quota}}),
                                quota if isinstance(quota, str) else '')
                        if 'describe-availability-zones' in arguments:
                            return subprocess.CompletedProcess(arguments, 0,
                                json.dumps({'AvailabilityZones': [{'ZoneName': region + 'a'}]}), '')
                        if 'describe-spot-price-history' in arguments and '--availability-zone' not in arguments:
                            return subprocess.CompletedProcess(arguments, 0, json.dumps({'SpotPriceHistory': []}), '')
                        self.assertNotIn('describe-instance-types', arguments)
                        return execute(arguments, capture_output=capture_output, text=text,
                                       timeout=timeout, check=check, env=env)

                    subject.execute = quota_execute
                    with mock.patch.object(deploy, 'largest_gate_vcpus', wraps=deploy.largest_gate_vcpus) as count_vcpus:
                        with redirect_stdout(StringIO()) as captured:
                            subject.prices()
                        output = captured.getvalue()
                        self.assertIn('us-east-1 r7a.8xlarge us-east-1a unavailable', output)
                        count_vcpus.assert_called_once_with(tuple(instance_types.split()))
                    codes = ('L-34B43A08', 'L-3819A6DF') if command == 'prices' else ('L-34B43A08',)
                    self.assertEqual(calls, [(region, code) for region in quotas for code in codes])
                    self.assertEqual([line for line in output.splitlines() if ': G and VT' in line],
                                     [f'{region}: G and VT Spot quota 48 vCPUs' for region in quotas]
                                     if command == 'prices' else [])
                    lines = [line for line in output.splitlines()
                             if ': Spot' in line or ': cannot run' in line or ': gate vCPU' in line]
                    expected: list[str] = []
                    for region, quota in quotas.items():
                        if isinstance(quota, str):
                            line = next(line for line in lines if line.startswith(region + ': Spot vCPU quota unknown:'))
                            if quota == 'timeout':
                                self.assertIn('timed out', line)
                            else:
                                self.assertIn('AccessDenied: [redacted]', line)
                            expected.append(line)
                        else:
                            expected.append(f'{region}: Spot quota {quota} vCPUs')
                            if quota < largest:
                                expected.append(f'{region}: cannot run one gate ({largest} vCPUs); ask AWS for a Spot vCPU quota increase in this region.')
                    self.assertEqual(lines, expected)
                    self.assertNotIn('fixture-admin-secret', output)

    def test_prices_prints_whole_quotas_and_the_header_after_the_passphrase_prompt(self) -> None:
        text_setting(self.root / 'cloud_gate.conf', 'spot_candidate_regions', 'us-east-1')
        subject = self.deployment()
        credentials = subject.admin.get()
        prompted = False

        def unlock() -> admin_secrets.AdminCredentials:
            nonlocal prompted
            if not prompted:
                print('Admin passphrase: ')
                prompted = True
            return credentials

        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            if 'get-service-quota' in arguments:
                reply: dict[str, object] = {'Quota': {'Value': 300.0}}
            elif 'describe-availability-zones' in arguments:
                reply = {'AvailabilityZones': []}
            else:
                reply = {'SpotPriceHistory': []}
            return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

        subject.execute = execute
        with mock.patch.object(subject.admin, 'get', side_effect=unlock), redirect_stdout(StringIO()) as captured:
            subject.prices()
        lines = captured.getvalue().splitlines()
        self.assertEqual(lines, ['Admin passphrase: ', 'region type zone price', 'us-east-1: Spot quota 300 vCPUs',
                                'us-east-1: G and VT Spot quota 300 vCPUs'])

    def test_prices_continues_after_a_failed_g_quota_read_without_error_details(self) -> None:
        text_setting(self.root / 'cloud_gate.conf', 'regions', 'us-east-1 us-west-2')
        for failure, reason in (('denied', 'AccessDeniedException'), ('timeout', 'TimeoutExpired'), ('malformed', 'KeyError')):
            with self.subTest(failure=failure):
                subject = self.deployment()

                def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
                    args = list(arguments)
                    region = args[args.index('--region') + 1]
                    reply: dict[str, object]
                    if 'get-service-quota' in args:
                        code = args[args.index('--quota-code') + 1]
                        if code == 'L-3819A6DF' and region == 'us-east-1':
                            if failure == 'denied':
                                return subprocess.CompletedProcess(args, 1, '',
                                    'An error occurred (AccessDeniedException) when calling GetServiceQuota: '
                                    + 'fixture-admin-secret arn:aws:iam::123456789012:user/private')
                            if failure == 'timeout':
                                raise subprocess.TimeoutExpired('fixture-admin-secret', 1)
                            reply = {}
                        else:
                            reply = {'Quota': {'Value': 48 if code == 'L-3819A6DF' else 128}}
                    elif 'describe-availability-zones' in args:
                        reply = {'AvailabilityZones': [{'ZoneName': region + 'a'}]}
                    else:
                        self.assertIn('describe-spot-price-history', args)
                        reply = {'SpotPriceHistory': []}
                    return subprocess.CompletedProcess(args, 0, json.dumps(reply), '')

                subject.execute = execute
                with redirect_stdout(StringIO()) as output:
                    subject.prices()
                lines = output.getvalue().splitlines()
                self.assertIn(f'us-east-1: G and VT Spot quota unknown: {reason}', lines)
                self.assertIn('us-west-2: G and VT Spot quota 48 vCPUs', lines)
                self.assertIn('us-west-2 r7a.8xlarge us-west-2a unavailable', lines)
                self.assertNotIn('fixture-admin-secret', output.getvalue())
                self.assertNotIn('arn:', output.getvalue())
                self.assertNotIn('123456789012', output.getvalue())

    def test_quota_status_reads_with_plan_key_and_prints_newest_request_without_ids(self) -> None:
        gates = self.root / 'cloud_gate.conf'
        home = conf.read(self.settings).text('region')
        other, candidate = 'us-west-2', 'eu-north-1'
        text_setting(gates, 'regions', home + ' ' + other)
        text_setting(gates, 'spot_candidate_regions', other + ' ' + candidate)
        text_setting(gates, 'test_machines', 'g6.8xlarge gpu 32')
        applied = {'L-34B43A08': 120, 'L-3819A6DF': 32}
        day_ago = datetime.fromtimestamp(self.now - 86400, UTC)
        hours_ago = datetime.fromtimestamp(self.now - 10800, UTC).isoformat()
        history = 'list-requested-service-quota-change-history-by-quota'
        calls: list[tuple[str, str, str]] = []
        subject = self.deployment()

        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool,
                    timeout: float, check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            self.assertTrue(capture_output and text)
            self.assertFalse(check)
            self.assertGreater(timeout, 0)
            self.assertNotIn('--profile', arguments)
            assert env is not None
            self.assertEqual(env['AWS_ACCESS_KEY_ID'], QUOTA_PLAN_KEY.access_key_id)
            self.assertEqual(env['AWS_SECRET_ACCESS_KEY'], QUOTA_PLAN_KEY.secret_access_key)
            self.assertEqual(env['AWS_SHARED_CREDENTIALS_FILE'], '/dev/null')
            self.assertEqual(env['AWS_CONFIG_FILE'], '/dev/null')
            self.assertNotIn('AWS_PROFILE', env)
            self.assertNotIn('AWS_SESSION_TOKEN', env)
            region = arguments[arguments.index('--region') + 1]
            operation = arguments[arguments.index('service-quotas') + 1]
            code = arguments[arguments.index('--quota-code') + 1]
            self.assertIn(operation, ('get-service-quota', history))
            self.assertEqual(list(arguments), ['aws', '--region', region, 'service-quotas', operation,
                '--service-code', 'ec2', '--quota-code', code, '--output', 'json'])
            calls.append((region, code, operation))
            reply: dict[str, object]
            if operation == 'get-service-quota':
                reply = {'Quota': {'Value': applied[code], 'QuotaName': 'private-name', 'QuotaArn': 'arn:private-quota'}}
            else:
                rows: list[dict[str, object]] = []
                if (region, code) == (home, 'L-34B43A08'):
                    rows = [{'DesiredValue': 128, 'Status': 'APPROVED', 'Created': day_ago.timestamp(),
                             'LastUpdated': self.now},
                            {'DesiredValue': 129, 'Status': 'CASE_OPENED', 'CaseId': 'case-fixture',
                             'Created': hours_ago, 'LastUpdated': hours_ago,
                             'Id': 'private-request', 'Requester': '123456789012', 'QuotaArn': 'arn:private-quota'}]
                elif (region, code) == (other, 'L-34B43A08'):
                    rows = [{'DesiredValue': 130, 'Status': 'FUTURE_STATUS', 'Created': hours_ago},
                            {'DesiredValue': 128, 'Status': 'PENDING', 'Created': day_ago.timestamp()}]
                elif (region, code) == (other, 'L-3819A6DF'):
                    rows = [{'DesiredValue': 8, 'Status': 'APPROVED', 'Created': self.now - 7 * 86400},
                            {'DesiredValue': 4, 'Status': 'PENDING', 'Created': None,
                             'LastUpdated': day_ago.isoformat().replace('+00:00', 'Z')}]
                reply = {'RequestedQuotas': rows}
            return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

        subject.execute = execute
        before = {path.relative_to(self.root): path.read_bytes() if path.is_file() else None
                  for path in self.root.rglob('*')}
        with (mock.patch.dict(os.environ, {'AWS_SESSION_TOKEN': 'ambient-token', 'AWS_PROFILE': 'ambient-profile'}),
              mock.patch.object(plan_identity, 'plan_credentials', return_value=QUOTA_PLAN_KEY) as plan_key,
              mock.patch.object(subject.admin, 'get', side_effect=AssertionError('The report must not read the admin key')),
              mock.patch.object(admin_secrets, 'credentials_file', side_effect=AssertionError('The report must not load the admin path')),
              mock.patch.object(deploy, 'Deployment', return_value=subject),
              mock.patch.object(sys, 'argv', ['deploy.py', 'quota-status', '--settings', str(self.settings)]),
              mock.patch.object(deploy, 'write_text_atomic', side_effect=AssertionError('The report must not write')),
              mock.patch.object(deploy, 'write_bytes_atomic', side_effect=AssertionError('The report must not write')),
              mock.patch.object(subject, '_guard', side_effect=AssertionError('The report must not change the ledger')),
              redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors):
            self.assertEqual(deploy.main(), 0, errors.getvalue())
        plan_key.assert_called_once_with()
        after = {path.relative_to(self.root): path.read_bytes() if path.is_file() else None
                 for path in self.root.rglob('*')}
        record = self.state.relative_to(self.root) / quota_requests.RECORD_PATH
        quota_paths = {record.parent, record, record.with_name('controller.lock')}
        self.assertEqual(before, {path: value for path, value in after.items() if path not in quota_paths})
        self.assertEqual(quota_requests.read(self.state), quota_requests.QuotaRequestSnapshot(self.now, (
            quota_requests.OpenQuotaRequest(home, 'L-34B43A08', 'Standard Spot',
                '129', 'CASE_OPENED', 'case-fixture', hours_ago),
            quota_requests.OpenQuotaRequest(other, 'L-34B43A08', 'Standard Spot',
                '130', 'FUTURE_STATUS', '', hours_ago),
            quota_requests.OpenQuotaRequest(other, 'L-34B43A08', 'Standard Spot',
                '128', 'PENDING', '', day_ago.isoformat()),
            quota_requests.OpenQuotaRequest(other, 'L-3819A6DF', 'G and VT Spot',
                '4', 'PENDING', '', day_ago.isoformat()),
        )))
        # The candidate region has only a price read, so the report reads no quota there.
        self.assertEqual(calls, [(region, code, operation) for region, code in (
            (home, 'L-34B43A08'), (home, 'L-3819A6DF'), (other, 'L-34B43A08'), (other, 'L-3819A6DF'))
            for operation in ('get-service-quota', history)])
        self.assertEqual(output.getvalue().splitlines(), [
            home, '  Standard Spot: 120 vCPUs applied, 128 vCPUs needed',
            '    Newest request: CASE_OPENED for 129 vCPUs (3h old).',
            '  G and VT Spot: 32 vCPUs applied, 4 vCPUs needed', '    No requests.', '',
            other, '  Standard Spot: 120 vCPUs applied, 128 vCPUs needed',
            '    Newest request: FUTURE_STATUS for 130 vCPUs (3h old).',
            '  G and VT Spot: 32 vCPUs applied, 4 vCPUs needed',
            '    Newest request: PENDING for 4 vCPUs (1d old).', '',
            f'Summary: GPU trial needs 32 vCPUs; quota fits: {home}, {other}; '
            + f'open requests: {home} Standard Spot 129 vCPUs (CASE_OPENED), '
            + f'{other} Standard Spot 130 vCPUs (FUTURE_STATUS), '
            + f'{other} Standard Spot 128 vCPUs (PENDING), '
            + f'{other} G and VT Spot 4 vCPUs (PENDING)'])
        for private in ('private-name', 'private-request', 'case-fixture', '123456789012', 'arn:',
                        'fixture-admin-id', 'fixture-admin-secret', QUOTA_PLAN_KEY.access_key_id,
                        QUOTA_PLAN_KEY.secret_access_key):
            self.assertNotIn(private, output.getvalue() + errors.getvalue())

    def test_quota_status_continues_after_regional_failures_and_exits_one(self) -> None:
        gates = self.root / 'cloud_gate.conf'
        home = conf.read(self.settings).text('region')
        other = 'us-west-2'
        text_setting(gates, 'regions', home + ' ' + other)
        text_setting(gates, 'test_machines', 'g6.8xlarge gpu 32')
        history = 'list-requested-service-quota-change-history-by-quota'
        cases = (
            ('get-service-quota', 'AccessDeniedException'), (history, 'AccessDeniedException'),
            ('timeout', ''), ('uncoded', ''),
            ('get-service-quota', 'InvalidClientTokenId'), ('get-service-quota', 'UnrecognizedClientException'),
            ('get-service-quota', 'AuthFailure'), ('get-service-quota', 'SignatureDoesNotMatch'),
            (history, 'AuthFailure'),
        )
        for failure, error_code in cases:
            with self.subTest(failure=failure, error_code=error_code):
                subject = self.deployment()
                calls: list[tuple[str, str, str]] = []

                def execute(arguments: Sequence[str], *, capture_output: bool, text: bool,
                            timeout: float, check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
                    _ = capture_output, text, check, env
                    region = arguments[arguments.index('--region') + 1]
                    operation = arguments[arguments.index('service-quotas') + 1]
                    code = arguments[arguments.index('--quota-code') + 1]
                    self.assertIn(operation, ('get-service-quota', history))
                    calls.append((region, code, operation))
                    if region == home and code == 'L-34B43A08':
                        if failure == 'timeout':
                            raise subprocess.TimeoutExpired('private-timeout', timeout)
                        if failure == 'uncoded' or operation == failure:
                            action = 'GetServiceQuota' if operation == 'get-service-quota' else 'ListRequestedServiceQuotaChangeHistoryByQuota'
                            reason = 'private-error' if failure == 'uncoded' else (
                                f'An error occurred ({error_code}) when calling the {action} operation: private-error arn:private')
                            return subprocess.CompletedProcess(arguments, 1, '', reason)
                    reply: dict[str, object] = {'Quota': {'Value': 128}}
                    if operation == history:
                        reply = {'RequestedQuotas': []}
                    return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

                subject.execute = execute
                with (mock.patch.object(plan_identity, 'plan_credentials', return_value=QUOTA_PLAN_KEY),
                      mock.patch.object(deploy, 'Deployment', return_value=subject),
                      mock.patch.object(sys, 'argv', ['deploy.py', 'quota-status', '--settings', str(self.settings)]),
                      redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors):
                    self.assertEqual(deploy.main(), 1)
                if error_code and error_code != 'AccessDeniedException':
                    expected_calls = [(home, 'L-34B43A08', 'get-service-quota')]
                    if failure == history:
                        expected_calls.append((home, 'L-34B43A08', history))
                    self.assertEqual(calls, expected_calls)
                    self.assertEqual(output.getvalue(), '')
                    self.assertEqual(errors.getvalue(), 'quota-status: AWS rejected the plan key. '
                                                       + 'Run deploy.py plan-identity --check.\n')
                    continue
                self.assertEqual(errors.getvalue(), '')
                expected = error_code or ('PlanRefused' if failure == 'timeout' else 'AwsUnavailable')
                self.assertIn(f'    Quota status failed: {expected}', output.getvalue())
                self.assertIn((other, 'L-34B43A08', history), calls)
                self.assertIn((other, 'L-3819A6DF', history), calls)
                self.assertIn((home, 'L-3819A6DF', history), calls)
                summary = output.getvalue().splitlines()[-1]
                self.assertTrue(summary.startswith('Summary: GPU trial needs '))
                self.assertIn('request history unavailable: ' + home + ' Standard Spot', summary)
                self.assertIn('open requests: unknown', summary)
                for private in ('private-error', 'private-timeout', 'arn:'):
                    self.assertNotIn(private, output.getvalue() + errors.getvalue())

    def test_quota_status_summary_uses_the_trial_types_and_ignores_closed_requests(self) -> None:
        gates = self.root / 'cloud_gate.conf'
        home = conf.read(self.settings).text('region')
        text_setting(gates, 'regions', home)
        applied = 4
        for size, needed in (('g4dn.xlarge', 4), ('g6.8xlarge', 32)):
            with self.subTest(size=size):
                text_setting(gates, 'test_machines', machine_entries((size,), 'gpu'))
                subject = self.deployment()
                def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
                    operation = arguments[arguments.index('service-quotas') + 1]
                    if operation == 'get-service-quota':
                        reply: dict[str, object] = {'Quota': {'Value': applied}}
                    else:
                        self.assertEqual(operation, 'list-requested-service-quota-change-history-by-quota')
                        reply = {'RequestedQuotas': [{'DesiredValue': 4, 'Status': status}
                            for status in ('APPROVED', 'DENIED', 'CASE_CLOSED', 'NOT_APPROVED', 'INVALID_REQUEST')]}
                    return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')
                subject.execute = execute
                with (mock.patch.object(plan_identity, 'plan_credentials', return_value=QUOTA_PLAN_KEY),
                      redirect_stdout(StringIO()) as output):
                    self.assertTrue(subject.quota_status())
                self.assertIn('Newest request: APPROVED for 4 vCPUs (age unknown).', output.getvalue())
                fits = home if applied >= needed else 'no region has enough applied quota'
                self.assertEqual(output.getvalue().splitlines()[-1],
                    f'Summary: GPU trial needs {needed} vCPUs; quota fits: {fits}; open requests: none')

    def test_quota_status_summary_separates_unread_quotas_and_unread_history(self) -> None:
        gates = self.root / 'cloud_gate.conf'
        home = conf.read(self.settings).text('region')
        other = 'us-west-2'
        text_setting(gates, 'regions', home + ' ' + other)
        text_setting(gates, 'test_machines', 'g6.8xlarge gpu 32')
        needed = 32
        history = 'list-requested-service-quota-change-history-by-quota'
        for failure in ('get-service-quota', history):
            with self.subTest(failure=failure):
                subject = self.deployment()
                def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
                    region = arguments[arguments.index('--region') + 1]
                    operation = arguments[arguments.index('service-quotas') + 1]
                    code = arguments[arguments.index('--quota-code') + 1]
                    self.assertIn(operation, ('get-service-quota', history))
                    if region == home and code == 'L-3819A6DF' and operation == failure:
                        return subprocess.CompletedProcess(arguments, 1, '', 'fixture refusal')
                    reply: dict[str, object] = {'Quota': {'Value': needed}}
                    if operation == history:
                        reply = {'RequestedQuotas': [{'DesiredValue': needed, 'Status': 'PENDING'}]}
                    return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')
                subject.execute = execute
                with (mock.patch.object(plan_identity, 'plan_credentials', return_value=QUOTA_PLAN_KEY),
                      redirect_stdout(StringIO()) as output):
                    self.assertFalse(subject.quota_status())
                fits = f'{other}, unknown for {home}' if failure == 'get-service-quota' else f'{home}, {other}'
                self.assertEqual(output.getvalue().splitlines()[-1],
                    f'Summary: GPU trial needs {needed} vCPUs; quota fits: {fits}; open requests: unknown; '
                    + f'request history unavailable: {home} G and VT Spot')
                self.assertIn('PENDING', output.getvalue())

    def test_quota_status_omits_identifiers_from_a_closed_request(self) -> None:
        gates = self.root / 'cloud_gate.conf'
        text_setting(gates, 'test_machines', 'g6.xlarge gpu 4')
        subject = self.deployment()

        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            operation = arguments[arguments.index('service-quotas') + 1]
            reply: dict[str, object]
            if operation == 'get-service-quota':
                reply = {'Quota': {'Value': 4}}
            else:
                self.assertEqual(operation, 'list-requested-service-quota-change-history-by-quota')
                reply = {'RequestedQuotas': [{'DesiredValue': 4, 'Status': 'CASE_CLOSED', 'CaseId': 'case-private',
                    'Id': 'request-private', 'Requester': '123456789012', 'Created': self.now - 120,
                    'LastUpdated': 'invalid date'}]}
            return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

        subject.execute = execute
        with (mock.patch.object(plan_identity, 'plan_credentials', return_value=QUOTA_PLAN_KEY),
              redirect_stdout(StringIO()) as output):
            self.assertTrue(subject.quota_status())
        for identity in ('case-private', 'request-private', '123456789012'):
            self.assertNotIn(identity, output.getvalue())
        self.assertIn('    Newest request: CASE_CLOSED for 4 vCPUs (2m old).', output.getvalue())

    def test_quota_status_credential_refusal_stops_before_aws(self) -> None:
        plan_key = self.root / 'plan.gpg'
        for locked, message in (
            (False, 'The AWS plan key is missing. On natedev, run deploy.py plan-identity --approve-resources.'),
            (True, 'The AWS plan key is locked. Run github-warmup in a terminal on natedev.'),
        ):
            with self.subTest(locked=locked):
                if locked:
                    _ = plan_key.write_bytes(b'fixture-plan-key')
                    plan_key.chmod(0o600)
                subject = self.deployment()
                refusal = subprocess.CompletedProcess(['gpg'], 2, b'', b'[GNUPG:] ERROR pkdecrypt_failed 85\n')
                with (mock.patch.object(plan_identity, 'credential_path', return_value=plan_key),
                      mock.patch('scripts.aws_target.plan_identity._gpg', return_value=refusal),
                      mock.patch.object(subject.admin, 'get',
                                        side_effect=admin_secrets.SecretsRefused('Run deploy.py secrets in a terminal')) as admin_key,
                      mock.patch.object(subject, 'execute', side_effect=AssertionError('The refusal must stop AWS calls')),
                      mock.patch.object(deploy, 'Deployment', return_value=subject),
                      mock.patch.object(sys, 'argv', ['deploy.py', 'quota-status', '--settings', str(self.settings)]),
                      redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors):
                    self.assertEqual(deploy.main(), 1)
                self.assertEqual(output.getvalue(), '')
                self.assertEqual(errors.getvalue(), 'quota-status: ' + message + '\n')
                admin_key.assert_not_called()

    def test_quota_request_without_an_environment_override_reaches_aws_with_the_configured_file(self) -> None:
        gates = self.root / 'cloud_gate.conf'
        text_setting(gates, 'credential_file', str(self.credentials))
        expected = str(Path(conf.read(gates).text('credential_file')).expanduser())
        subject = self.deployment()
        calls: list[str] = []

        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool,
                    timeout: float, check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            self.assertTrue(capture_output and text)
            self.assertFalse(check)
            self.assertGreater(timeout, 0)
            self.assertIsNotNone(env)
            self.assertEqual(cast(dict[str, str], env)['AWS_SHARED_CREDENTIALS_FILE'], expected)
            self.assertIn('get-service-quota', arguments)
            calls.append(arguments[arguments.index('--region') + 1])
            return subprocess.CompletedProcess(arguments, 0, json.dumps({'Quota': {'Value': 300}}), '')

        subject.execute = execute
        with (mock.patch.dict(os.environ), mock.patch.object(deploy, 'Deployment', return_value=subject),
              mock.patch.object(sys, 'argv', ['deploy.py', 'quota-request', '--settings', str(self.settings)]),
              redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors):
            _ = os.environ.pop('AWS_SHARED_CREDENTIALS_FILE', None)
            self.assertEqual(deploy.main(), 0, errors.getvalue())
            self.assertEqual(os.environ['AWS_SHARED_CREDENTIALS_FILE'], expected)
        self.assertTrue(calls)

    def test_quota_request_prints_one_credential_refusal_and_stops_before_aws(self) -> None:
        message = 'Run deploy.py secrets in a terminal to restore the encrypted credentials'
        for error in (admin_secrets.SecretsRefused(message), deploy.DeploymentRefused(message)):
            with self.subTest(error=type(error).__name__):
                subject = self.deployment()
                with (mock.patch.object(subject.admin, 'get', side_effect=error) as get,
                      mock.patch.object(subject, 'execute', side_effect=AssertionError('The refusal must stop AWS calls')) as execute,
                      mock.patch.object(deploy, 'Deployment', return_value=subject),
                      mock.patch.object(sys, 'argv', ['deploy.py', 'quota-request', '--settings', str(self.settings)]),
                      redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors):
                    self.assertEqual(deploy.main(), 1)
                get.assert_called_once_with()
                execute.assert_not_called()
                self.assertEqual(output.getvalue(), '')
                self.assertEqual(errors.getvalue(), 'aws_deploy: ' + message + '\n')

    def test_quota_request_reconciles_saved_requests_after_a_successful_read(self) -> None:
        region, code = 'us-east-1', 'L-34B43A08'
        pending = quota_requests.OpenQuotaRequest(region, code, 'Standard Spot', '128', 'PENDING', '', '')
        old_read_at = self.now - 100
        cases = (
            ('sufficient quota', ({'Quota': {'Value': 128}},), True, ()),
            ('closed reply', ({'Quota': {'Value': 5}}, {'RequestedQuotas': [{'Status': 'CASE_CLOSED', 'DesiredValue': 128}]},
                              {'RequestedQuota': {'Status': 'APPROVED'}}), True, ()),
            ('failed history read', ({'Quota': {'Value': 5}}, aws_cli.AwsUnavailable('test error')), False, (pending,)),
        )
        for case, replies, success, expected in cases:
            with self.subTest(case=case):
                quota_requests.save(self.state, {pending.quota: (pending,)}, old_read_at, complete=True)
                with (mock.patch.object(deploy, 'quota_targets', return_value=(((region,), code, 128, 'Spot'),)),
                      mock.patch.object(aws_cli.AwsCli, 'call', side_effect=replies) as call,
                      redirect_stdout(StringIO())):
                    self.assertEqual(self.deployment().quota_request(), success)
                self.assertEqual(call.call_count, len(replies))
                snapshot = quota_requests.read(self.state)
                self.assertEqual(snapshot.requests, expected)
                self.assertEqual(snapshot.read_at, self.now if success else old_read_at)

    def test_quota_request_clears_saved_request_when_submission_fails_after_empty_history(self) -> None:
        region, code = 'us-east-1', 'L-34B43A08'
        pending = quota_requests.OpenQuotaRequest(region, code, 'Standard Spot', '128', 'PENDING', '', '')
        quota_requests.save(self.state, {pending.quota: (pending,)}, self.now - 100, complete=True)
        replies: tuple[object, ...] = (
            {'Quota': {'Value': 5}}, {'RequestedQuotas': []}, aws_cli.AwsUnavailable('fixture submission failed'))
        with (mock.patch.object(deploy, 'quota_targets', return_value=(((region,), code, 128, 'Spot'),)),
              mock.patch.object(aws_cli.AwsCli, 'call', side_effect=replies) as call,
              redirect_stdout(StringIO())):
            self.assertFalse(self.deployment().quota_request())
        self.assertEqual(call.call_count, 3)
        self.assertEqual(quota_requests.read(self.state), quota_requests.QuotaRequestSnapshot(self.now, ()))

    def quota_command_lock_is_held(self) -> bool:
        path = (self.state / quota_requests.RECORD_PATH).with_name('controller.lock')
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def test_quota_commands_hold_the_lock_across_aws_reads_and_save(self) -> None:
        region, code = 'us-east-1', 'L-34B43A08'
        for command in ('quota_request', 'quota_status'):
            with self.subTest(command=command):
                subject = self.deployment()
                held: list[tuple[str, bool]] = []

                def aws_call(operation: str, *_args: str, **_kwargs: object) -> dict[str, object]:
                    held.append((operation, self.quota_command_lock_is_held()))
                    if operation == 'get-service-quota':
                        return {'Quota': {'Value': 128}}
                    self.assertEqual(operation, 'list-requested-service-quota-change-history-by-quota')
                    return {'RequestedQuotas': []}

                def write_record(path: Path, value: str, *, new_file_mode: int | None = None) -> None:
                    held.append(('save', self.quota_command_lock_is_held()))
                    write_text_atomic(path, value, new_file_mode=new_file_mode)

                with (mock.patch.object(deploy, 'quota_targets', return_value=(((region,), code, 128, 'Spot'),)),
                      mock.patch.object(plan_identity, 'plan_credentials', return_value=QUOTA_PLAN_KEY),
                      mock.patch.object(aws_cli.AwsCli, 'call', side_effect=aws_call),
                      mock.patch.object(quota_requests, 'write_text_atomic', side_effect=write_record),
                      redirect_stdout(StringIO())):
                    self.assertTrue(subject.quota_request() if command == 'quota_request' else subject.quota_status())
                expected = [('get-service-quota', True)]
                if command == 'quota_status':
                    expected.append(('list-requested-service-quota-change-history-by-quota', True))
                self.assertEqual(held, [*expected, ('save', True)])
                self.assertFalse(self.quota_command_lock_is_held())

    def test_quota_request_restart_recovers_an_accepted_request_without_resubmitting(self) -> None:
        region, code = 'us-east-1', 'L-34B43A08'
        accepted: dict[str, object] = {'Status': 'PENDING', 'DesiredValue': 128}
        history: list[dict[str, object]] = []
        operations: list[str] = []
        lock_at_exit: list[bool] = []

        def aws_call(operation: str, *_args: str, **_kwargs: object) -> dict[str, object]:
            operations.append(operation)
            if operation == 'get-service-quota':
                return {'Quota': {'Value': 5}}
            if operation == 'list-requested-service-quota-change-history-by-quota':
                return {'RequestedQuotas': history}
            self.assertEqual(operation, 'request-service-quota-increase')
            history.append(accepted)
            return {'RequestedQuota': accepted}

        def interrupt_save(*_args: object, **_kwargs: object) -> None:
            lock_at_exit.append(self.quota_command_lock_is_held())
            raise SystemExit(1)

        with (mock.patch.object(deploy, 'quota_targets', return_value=(((region,), code, 128, 'Spot'),)),
              mock.patch.object(aws_cli.AwsCli, 'call', side_effect=aws_call),
              redirect_stdout(StringIO())):
            with mock.patch.object(quota_requests, 'save', side_effect=interrupt_save), self.assertRaises(SystemExit):
                _ = self.deployment().quota_request()
            with self.assertRaises(FileNotFoundError):
                _ = quota_requests.read(self.state)
            self.assertFalse(self.quota_command_lock_is_held())
            self.assertTrue(self.deployment().quota_request())
        self.assertEqual(quota_requests.read(self.state), quota_requests.QuotaRequestSnapshot(self.now, (
            quota_requests.OpenQuotaRequest(region, code, 'Standard Spot', '128', 'PENDING', '', ''),
        )))
        self.assertEqual(operations, [
            'get-service-quota', 'list-requested-service-quota-change-history-by-quota', 'request-service-quota-increase',
            'get-service-quota', 'list-requested-service-quota-change-history-by-quota',
        ])
        self.assertEqual(lock_at_exit, [True])

    def test_quota_request_uses_admin_credentials_and_continues_after_regional_failures(self) -> None:
        get_quota = 'get-service-quota'
        history = 'list-requested-service-quota-change-history-by-quota'
        request = 'request-service-quota-increase'
        cases = (
            (300.0, '', '', '', True),
            (128, '', '', '', True),
            (5, 'PENDING', '', '', True),
            (5, 'CASE_OPENED', '', '', True),
            (5, 'IN_PROGRESS', '', '', True),
            (5, '', 'PENDING', '', True),
            (5, 'APPROVED', 'CASE_OPENED', '', True),
            (5, 'DENIED', 'PENDING', '', True),
            (5, 'CASE_CLOSED', 'PENDING', '', True),
            (5, 'NOT_APPROVED', 'PENDING', '', True),
            (5, 'INVALID_REQUEST', 'PENDING', '', True),
            (5, '', '', get_quota, False),
            (5, '', '', history, False),
            (5, '', '', request, False),
            (5, '', '', 'timeout', False),
            (5, '', '', 'uncoded', False),
            (5, '', 'NOT_APPROVED', '', False))
        path = self.root / 'cloud_gate.conf'
        _ = path.write_text(re.sub(r'(?m)^regions=.*$', 'regions=us-east-1 us-west-2',
                                  re.sub(r'(?m)^spot_candidate_regions=.*$',
                                         'spot_candidate_regions=us-east-2 us-west-2', path.read_text())))
        request_id = 'fixture-request'
        case_id = 'fixture-case'
        account_id = 'fixture-account'
        for quota, history_status, request_status, failure, success in cases:
            with self.subTest(quota=quota, history=history_status, request=request_status, failure=failure):
                subject = self.deployment()
                subject.admin.credentials = subject.admin.get()
                calls: list[tuple[str, str]] = []
                gpu_regions: list[str] = []

                def execute(arguments: Sequence[str], *, capture_output: bool, text: bool,
                            timeout: float, check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
                    self.assertTrue(capture_output)
                    self.assertTrue(text)
                    self.assertFalse(check)
                    region = arguments[arguments.index('--region') + 1]
                    operation = arguments[arguments.index('service-quotas') + 1]
                    self.assertNotIn('--profile', arguments)
                    self.assertIsNotNone(env)
                    self.assertEqual(cast(dict[str, str], env)['AWS_ACCESS_KEY_ID'], 'fixture-admin-id')
                    self.assertEqual(cast(dict[str, str], env)['AWS_SECRET_ACCESS_KEY'], 'fixture-admin-secret')
                    if arguments[arguments.index('--quota-code') + 1] == 'L-3819A6DF':
                        self.assertEqual(operation, get_quota)
                        gpu_regions.append(region)
                        return subprocess.CompletedProcess(arguments, 0, json.dumps({'Quota': {'Value': 4}}), '')
                    expected = ['service-quotas', operation, '--service-code', 'ec2', '--quota-code', 'L-34B43A08']
                    if operation == request:
                        expected.extend(['--desired-value', '128'])
                    self.assertEqual(list(arguments[arguments.index('service-quotas'):]), [*expected, '--output', 'json'])
                    calls.append((region, operation))
                    if region == 'us-west-2':
                        self.assertEqual(operation, get_quota)
                        reply: dict[str, object] = {'Quota': {'Value': 300.0}}
                    elif operation == failure:
                        code = 'TooManyRequestsException' if operation == request else 'AccessDeniedException'
                        return subprocess.CompletedProcess(arguments, 1, '',
                            f'An error occurred ({code}) when calling the quota operation: '
                            + f'fixture-admin-secret arn:aws:iam::{account_id}:user/private RequestId: {request_id} CaseId: {case_id}')
                    elif failure == 'timeout' and operation == request:
                        raise subprocess.TimeoutExpired('fixture-admin-secret', timeout)
                    elif failure == 'uncoded' and operation == request:
                        return subprocess.CompletedProcess(arguments, 1, '', f'private failure {request_id} {case_id}')
                    elif operation == get_quota:
                        reply = {'Quota': {'Value': quota}}
                    elif operation == history:
                        rows = [{'Status': history_status, 'DesiredValue': 256.0,
                                 'Id': request_id, 'CaseId': case_id, 'Requester': account_id}] if history_status else []
                        if history_status == 'CASE_CLOSED':
                            del rows[0]['DesiredValue']
                        reply = {'RequestedQuotas': rows}
                    else:
                        self.assertEqual(operation, request)
                        reply = {'RequestedQuota': {'Status': request_status, 'DesiredValue': 128.0,
                            'Id': request_id, 'CaseId': case_id, 'Requester': account_id}}
                    return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

                subject.execute = execute
                with (mock.patch.object(deploy, 'Deployment', return_value=subject),
                      mock.patch.object(sys, 'argv', ['deploy.py', 'quota-request', '--settings', str(self.settings)]),
                      redirect_stdout(StringIO()) as captured):
                    self.assertEqual(deploy.main(), 0 if success else 1)
                lines = [line for line in captured.getvalue().splitlines() if 'G and VT' not in line]
                # us-east-2 has only a price read, so it gets no quota call.
                self.assertEqual(gpu_regions, ['us-east-1', 'us-west-2'])
                self.assertEqual([line for line in captured.getvalue().splitlines() if 'G and VT' in line],
                    [f'{region}: G and VT Spot quota 4 vCPUs; no request is needed for 4 vCPUs' for region in gpu_regions])
                self.assertEqual(lines[-1], 'us-west-2: Spot quota 300 vCPUs; no request is needed for 128 vCPUs')
                expected_operations = [get_quota]
                if quota < 128 and failure != get_quota:
                    expected_operations.append(history)
                    if failure != history and history_status not in {'PENDING', 'CASE_OPENED', 'IN_PROGRESS'}:
                        expected_operations.append(request)
                self.assertEqual(calls, [('us-east-1', operation) for operation in expected_operations] + [('us-west-2', get_quota)])
                if failure:
                    reason = {'timeout': 'TimeoutExpired', 'uncoded': 'AwsUnavailable',
                              request: 'TooManyRequestsException'}.get(failure, 'AccessDeniedException')
                    self.assertEqual(lines[0], f'us-east-1: Spot quota request failed: {reason}')
                elif quota >= 128:
                    self.assertEqual(lines[0], f'us-east-1: Spot quota {int(quota)} vCPUs; no request is needed for 128 vCPUs')
                elif history_status in {'PENDING', 'CASE_OPENED', 'IN_PROGRESS'}:
                    self.assertEqual(lines[0], f'us-east-1: open Spot quota request 256 vCPUs; status {history_status}')
                else:
                    self.assertEqual(lines[0], f'us-east-1: Spot quota request 128 vCPUs; status {request_status}')
                for private in ('fixture-admin-id', 'fixture-admin-secret', request_id, case_id, account_id):
                    self.assertNotIn(private, captured.getvalue())
                if not failure and quota < 128 and (history_status in {'PENDING', 'CASE_OPENED', 'IN_PROGRESS'}
                                                  or request_status in {'PENDING', 'CASE_OPENED'}):
                    already_open = history_status in {'PENDING', 'CASE_OPENED', 'IN_PROGRESS'}
                    self.assertEqual(quota_requests.read(self.state), quota_requests.QuotaRequestSnapshot(self.now, (
                        quota_requests.OpenQuotaRequest('us-east-1', 'L-34B43A08', 'Standard Spot',
                            '256' if already_open else '128', history_status if already_open else request_status,
                            case_id, ''),
                    )))

    def test_gpu_quota_request_cases_and_failures_in_each_gate_region(self) -> None:
        get_quota = 'get-service-quota'
        history = 'list-requested-service-quota-change-history-by-quota'
        request = 'request-service-quota-increase'
        candidates = ('us-west-2', 'us-east-2')
        gates = ('us-east-1', *candidates)
        text_setting(self.root / 'cloud_gate.conf', 'regions', ' '.join(gates))
        # eu-north-1 has only a price read, so it gets no quota call.
        text_setting(self.root / 'cloud_gate.conf', 'spot_candidate_regions', ' '.join((*candidates, 'eu-north-1')))
        cases = (
            (8, '', '', '', True),
            (4, '', '', '', True),
            (0, 'PENDING', '', '', True),
            (0, 'CASE_OPENED', '', '', True),
            (0, 'IN_PROGRESS', '', '', True),
            (0, '', 'PENDING', '', True),
            (0, 'APPROVED', 'CASE_OPENED', '', True),
            (0, 'DENIED', 'PENDING', '', True),
            (0, 'CASE_CLOSED', 'PENDING', '', True),
            (0, 'NOT_APPROVED', 'PENDING', '', True),
            (0, 'INVALID_REQUEST', 'PENDING', '', True),
            (0, '', 'DENIED', '', False),
            (0, '', 'NOT_APPROVED', '', False),
            (0, '', 'INVALID_REQUEST', '', False),
            (0, '', '', get_quota, False),
            (0, '', '', history, False),
            (0, '', '', request, False),
            (0, '', '', 'timeout', False),
            (0, '', '', 'uncoded', False),
            (0, '', '', 'malformed', False),
        )
        for selected_region in candidates:
            for quota, history_status, request_status, failure, success in cases:
                with self.subTest(region=selected_region, quota=quota, history=history_status,
                                  request=request_status, failure=failure):
                    subject = self.deployment()
                    calls: list[tuple[str, str, str]] = []

                    def execute(arguments: Sequence[str], *, capture_output: bool, text: bool,
                                timeout: float, check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
                        self.assertTrue(capture_output)
                        self.assertTrue(text)
                        self.assertFalse(check)
                        self.assertNotIn('--profile', arguments)
                        self.assertIsNotNone(env)
                        self.assertEqual(cast(dict[str, str], env)['AWS_ACCESS_KEY_ID'], 'fixture-admin-id')
                        region = arguments[arguments.index('--region') + 1]
                        code = arguments[arguments.index('--quota-code') + 1]
                        operation = arguments[arguments.index('service-quotas') + 1]
                        calls.append((region, code, operation))
                        expected = ['service-quotas', operation, '--service-code', 'ec2', '--quota-code', code]
                        if operation == request:
                            expected.extend(['--desired-value', '4'])
                        self.assertEqual(list(arguments[arguments.index('service-quotas'):]), [*expected, '--output', 'json'])
                        if code == 'L-34B43A08':
                            self.assertIn(region, gates)
                            self.assertEqual(operation, get_quota)
                            reply: dict[str, object] = {'Quota': {'Value': 128}}
                        elif region != selected_region:
                            self.assertEqual(code, 'L-3819A6DF')
                            self.assertEqual(operation, get_quota)
                            reply = {'Quota': {'Value': 4}}
                        elif operation == failure:
                            return subprocess.CompletedProcess(arguments, 1, '',
                                'An error occurred (AccessDeniedException) when calling the quota operation: '
                                + 'private-request private-case private-account fixture-admin-secret')
                        elif operation == request and failure == 'timeout':
                            raise subprocess.TimeoutExpired('private-request', timeout)
                        elif operation == request and failure == 'uncoded':
                            return subprocess.CompletedProcess(arguments, 1, '', 'private-request private-case private-account')
                        elif operation == get_quota:
                            reply = {'Quota': {'Value': quota}}
                        elif operation == history:
                            reply = {'RequestedQuotas': [{'Status': history_status, 'DesiredValue': 8,
                                'Id': 'private-request', 'CaseId': 'private-case', 'Requester': 'private-account'}]
                                if history_status else []}
                        else:
                            self.assertEqual(operation, request)
                            reply = {} if failure == 'malformed' else {'RequestedQuota': {'Status': request_status,
                                'Id': 'private-request', 'CaseId': 'private-case', 'Requester': 'private-account'}}
                        return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')

                    subject.execute = execute
                    with (mock.patch.object(deploy, 'Deployment', return_value=subject),
                          mock.patch.object(sys, 'argv', ['deploy.py', 'quota-request', '--settings', str(self.settings)]),
                          redirect_stdout(StringIO()) as captured):
                        self.assertEqual(deploy.main(), 0 if success else 1)
                    expected_calls = [(region, 'L-34B43A08', get_quota) for region in gates]
                    for region in gates:
                        expected_calls.append((region, 'L-3819A6DF', get_quota))
                        if region == selected_region and quota < 4 and failure != get_quota:
                            expected_calls.append((region, 'L-3819A6DF', history))
                            if failure != history and history_status not in {'PENDING', 'CASE_OPENED', 'IN_PROGRESS'}:
                                expected_calls.append((region, 'L-3819A6DF', request))
                    self.assertEqual(calls, expected_calls)
                    lines = captured.getvalue().splitlines()
                    standard = [f'{region}: Spot quota 128 vCPUs; no request is needed for 128 vCPUs' for region in gates]
                    self.assertEqual(lines[:len(gates)], standard)
                    if failure:
                        reason = {'timeout': 'TimeoutExpired', 'uncoded': 'AwsUnavailable', 'malformed': 'KeyError'}.get(
                            failure, 'AccessDeniedException')
                        expected_line = f'{selected_region}: G and VT Spot quota request failed: {reason}'
                    elif quota >= 4:
                        expected_line = f'{selected_region}: G and VT Spot quota {quota} vCPUs; no request is needed for 4 vCPUs'
                    elif history_status in {'PENDING', 'CASE_OPENED', 'IN_PROGRESS'}:
                        expected_line = f'{selected_region}: open G and VT Spot quota request 8 vCPUs; status {history_status}'
                    else:
                        expected_line = f'{selected_region}: G and VT Spot quota request 4 vCPUs; status {request_status}'
                    self.assertEqual(lines, [*standard, *[
                        expected_line if region == selected_region else
                        f'{region}: G and VT Spot quota 4 vCPUs; no request is needed for 4 vCPUs' for region in gates]])
                    for private in ('private-request', 'private-case', 'private-account', 'fixture-admin-id', 'fixture-admin-secret'):
                        self.assertNotIn(private, captured.getvalue())
                    if request_status in {'PENDING', 'CASE_OPENED'}:
                        snapshot = quota_requests.read(self.state)
                        self.assertEqual(snapshot.requests, (quota_requests.OpenQuotaRequest(
                            selected_region, 'L-3819A6DF', 'G and VT Spot', '4', request_status, 'private-case', ''),))

    def test_regional_gate_stack_reuses_home_resources_and_copies_missing_image(self) -> None:
        subject, commands = self.gate_fixture()
        home_api = subject._api(aws_config.read_deployment_settings(self.settings))  # pyright: ignore[reportPrivateUsage]
        original = home_api.execute
        copied = False
        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            args = list(arguments)
            region = args[args.index('--region') + 1]
            operation = args[args.index('--region') + 3]
            reply: dict[str, object] = {}
            nonlocal copied
            if operation == 'describe-vpcs':
                reply = {'Vpcs': [{'VpcId': 'vpc-fixture-west'}]}
            elif operation == 'describe-images':
                reply = {'Images': [{'ImageId': 'ami-fixture-home', 'Name': 'fixture-nixos', 'OwnerId': 'fixture-owner'}]
                         if region == 'us-east-2' else []}
            elif operation == 'copy-image':
                copied = True
                reply = {'ImageId': 'ami-fixture-west'}
            elif operation == 'describe-stacks' and region == 'us-west-2':
                reply = {'Stacks': [{'StackStatus': 'CREATE_COMPLETE', 'StackId': 'fixture-stack-west',
                    'Outputs': [{'OutputKey': key, 'OutputValue': value} for key, value in
                    {'GateLaunchTemplate': 'lt-west', 'GateLaunchVersion': '2', 'GateSecurityGroup': 'sg-west'}.items()]}]}
            elif operation not in ('deploy', 'wait'):
                return original(arguments, capture_output=True, text=True, timeout=1, check=False)
            commands.append(args)
            return subprocess.CompletedProcess(args, 0, json.dumps(reply), '')
        api = aws_target.AwsCli('fixture', 'us-east-2', 1, execute=execute)
        settings = aws_config.read_deployment_settings(self.settings)
        home = {'GateProfileArn': 'fixture-profile', 'GateRoleArn': 'fixture-role'}
        digests = deploy.RegionalStackDigests.read(subject.directory)
        result = subject.regional_gate_stack(api, settings, home, {}, subject.regional_network(api, settings, 'us-west-2'), digests)
        self.assertTrue(copied)
        self.assertEqual(result['image'], 'ami-fixture-west')
        self.assertEqual(result['region'], 'us-west-2')
        self.assertEqual(subject.regional_gate_stack(api, settings, home, {},
            subject.regional_network(api, settings, 'us-west-2'), digests), result)
        self.assertEqual(sum('copy-image' in command for command in commands), 1)
        self.assertEqual(sum('deploy' in command and settings.stack_name + '-gates-us-west-2' in command for command in commands), 1)
        query = next(command for command in commands if 'describe-images' in command and '--owners' in command)
        self.assertIn('fixture-owner', query)
        self.assertIn('Name=name,Values=fixture-nixos', query)
        resources = ledger.mapping(deploy.region_gate_template()['Resources'])
        self.assertEqual(len(resources), 7)
        self.assertFalse(any(ledger.text(ledger.mapping(row), 'Type').startswith('AWS::IAM::') and name != 'GateExpiryRole'
                             for name, row in resources.items()))
        self.assertNotIn('GateBucket', resources)
        self.assertNotIn('GateProfile', resources)
        gate = conf.read_or_repository('cloud_gate')
        regions = {*gate.words('regions'), *gate.words('spot_candidate_regions')}
        limits = (('GateSecurityGroup', 'GroupName', 255), ('GateLaunchTemplate', 'LaunchTemplateName', 128),
                  ('GateExpiryRole', 'RoleName', 64), ('GateExpiryFunction', 'FunctionName', 64),
                  ('GateExpiryLog', 'LogGroupName', 512), ('GateExpirySchedule', 'Name', 64))
        for name, key, limit in limits:
            properties = ledger.mapping(ledger.mapping(resources[name])['Properties'])
            value = ledger.text(ledger.mapping(properties[key]), 'Fn::Sub')
            for region in regions:
                with self.subTest(name=name, region=region):
                    named = value.replace('${DeploymentId}', 'f' * 32).replace('${AWS::Region}', region)
                    self.assertLessEqual(len(named), limit)

    def test_concurrent_regional_deploys_read_private_templates(self) -> None:
        first, _commands = self.gate_fixture()
        other_state = self.root / 'other-state'
        other_state.mkdir()
        _ = (other_state / 'deployment.json').write_bytes((first.directory / 'deployment.json').read_bytes())
        settings = aws_config.read_deployment_settings(self.settings)
        home = {'GateProfileArn': 'fixture-profile'}
        network = deploy.RegionalNetwork('us-west-2', 'fixture-vpc', [], 'fixture-image')
        definition = deploy.region_gate_template()
        templates = ({**definition, 'Description': 'first template'}, {**definition, 'Description': 'second template'})
        paths: list[Path] = []
        outputs = {'GateLaunchTemplate': 'lt-west', 'GateLaunchVersion': '1', 'GateSecurityGroup': 'sg-west'}

        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            args = list(arguments)
            if 'describe-stacks' in args:
                reply = {'Stacks': [{'StackStatus': 'CREATE_COMPLETE', 'StackId': 'fixture-stack',
                    'Outputs': [{'OutputKey': key, 'OutputValue': value} for key, value in outputs.items()]}]}
                return subprocess.CompletedProcess(args, 0, json.dumps(reply), '')
            self.assertIn('deploy', args)
            path = Path(args[args.index('--template-file') + 1])
            index = len(paths)
            paths.append(path)
            if index == 0:
                # Start the second deploy before the first CLI reads its template.
                _ = second.regional_gate_stack(api, settings, home, {}, network,
                    deploy.RegionalStackDigests.read(second.directory))
            self.assertEqual(cast(object, json.loads(path.read_text())), templates[index])
            return subprocess.CompletedProcess(args, 0, '', '')

        second = deploy.Deployment(self.settings, other_state, first.output, execute=execute, clock=first.clock)
        api = aws_target.AwsCli('fixture', 'us-east-2', 1, execute=execute)
        with mock.patch.object(deploy, 'region_gate_template', side_effect=templates):
            _ = first.regional_gate_stack(api, settings, home, {}, network,
                deploy.RegionalStackDigests.read(first.directory))
        self.assertEqual(len(set(paths)), 2)
        for path in paths:
            self.assertFalse(path.parent.exists())

    def regional_stack_fixture(self, stack: dict[str, str]) -> tuple[deploy.Deployment, list[list[str]], aws_target.AwsCli]:
        """A regional stack in the state stack['status']; an empty status means the stack does not exist yet.

        stack['deploy'] is 'fails' or 'passes', and the fixture sets it to 'done' after a passing deploy."""
        subject, commands = self.gate_fixture()
        original = subject._api(aws_config.read_deployment_settings(self.settings)).execute  # pyright: ignore[reportPrivateUsage]
        def stamp(at: int) -> str:
            return datetime.fromtimestamp(at, UTC).isoformat()
        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            args = list(arguments)
            region = args[args.index('--region') + 1]
            operation = args[args.index('--region') + 3]
            reply: dict[str, object] = {}
            if operation == 'describe-vpcs':
                reply = {'Vpcs': [{'VpcId': 'vpc-fixture-west'}]}
            elif operation == 'describe-images':
                reply = {'Images': [{'ImageId': 'ami-fixture', 'Name': 'fixture-nixos', 'OwnerId': 'fixture-owner'}]}
            elif operation == 'describe-stacks' and region == 'us-west-1' and stack['deploy'] != 'done':
                if not stack['status']:
                    return subprocess.CompletedProcess(args, 255, '', 'An error occurred (ValidationError): Stack with id x does not exist')
                reply = {'Stacks': [{'StackStatus': stack['status']}]}
            elif operation == 'describe-stacks' and region == 'us-west-1':
                reply = {'Stacks': [{'StackStatus': 'CREATE_COMPLETE', 'Outputs': [
                    {'OutputKey': key, 'OutputValue': value} for key, value in
                    {'GateLaunchTemplate': 'lt-west', 'GateLaunchVersion': '1', 'GateSecurityGroup': 'sg-west'}.items()]}]}
            elif operation == 'deploy':
                commands.append(args)
                if stack['deploy'] == 'fails':
                    return subprocess.CompletedProcess(args, 255, '', 'aws: [ERROR]: Failed to create/update the stack.')
                stack['deploy'] = 'done'
                return subprocess.CompletedProcess(args, 0, '', '')
            elif operation == 'describe-stack-events':
                reply = {'StackEvents': [
                    {'Timestamp': stamp(self.now), 'LogicalResourceId': 'GateExpiryFunction',
                     'ResourceType': 'AWS::Lambda::Function', 'ResourceStatus': 'CREATE_FAILED',
                     'ResourceStatusReason': 'fixture runtime is not offered here'},
                    {'Timestamp': stamp(self.now - 600), 'LogicalResourceId': 'GateSecurityGroup',
                     'ResourceType': 'AWS::EC2::SecurityGroup', 'ResourceStatus': 'CREATE_FAILED',
                     'ResourceStatusReason': 'fixture failure of an earlier run'}]}
            elif operation not in ('delete-stack', 'wait'):
                return original(arguments, capture_output=True, text=True, timeout=1, check=False)
            commands.append(args)
            return subprocess.CompletedProcess(args, 0, json.dumps(reply), '')
        return subject, commands, aws_target.AwsCli('fixture', 'us-east-2', 1, execute=execute)

    def test_regional_stack_failure_names_the_region_and_the_failed_resources_of_this_run(self) -> None:
        subject, commands, api = self.regional_stack_fixture({'status': '', 'deploy': 'fails'})
        settings = aws_config.read_deployment_settings(self.settings)
        path = self.state / 'regional-stack-digests.json'
        prior = {'digest': 'a' * 64, 'StackId': 'fixture-stack', 'LastUpdatedTime': None}
        write_text_atomic(path, json.dumps({'us-west-1': prior, 'us-west-2': prior}))
        with self.assertRaises(aws_target.AwsUnavailable) as raised:
            _ = subject.regional_gate_stack(api, settings, {'GateProfileArn': 'p', 'GateRoleArn': 'r'}, {},
                subject.regional_network(api, settings, 'us-west-1'), deploy.RegionalStackDigests.read(self.state))
        lines = str(raised.exception).splitlines()
        self.assertEqual(lines[0], 'us-west-1: aws: [ERROR]: Failed to create/update the stack.')
        self.assertEqual(lines[1:], ['GateExpiryFunction (AWS::Lambda::Function): CREATE_FAILED: fixture runtime is not offered here'])
        self.assertEqual(remote.read_record(path), {'us-west-2': prior})
        command = next(command for command in commands if 'deploy' in command)
        self.assertFalse(Path(command[command.index('--template-file') + 1]).parent.exists())

    def test_regional_stack_whose_first_create_failed_is_removed_before_the_new_deploy(self) -> None:
        stack = {'status': '', 'deploy': 'passes'}
        subject, commands, api = self.regional_stack_fixture(stack)
        settings = aws_config.read_deployment_settings(self.settings)
        for status, removed in (('ROLLBACK_COMPLETE', True), ('', False)):
            with self.subTest(status=status or 'no stack'):
                stack.update(status=status, deploy='passes')
                commands.clear()
                with redirect_stdout(StringIO()) as output:
                    result = subject.regional_gate_stack(api, settings, {'GateProfileArn': 'p', 'GateRoleArn': 'r'}, {},
                        subject.regional_network(api, settings, 'us-west-1'), deploy.RegionalStackDigests.read(self.state))
                self.assertEqual(result['template'], 'lt-west')
                operations = [command[command.index('--region') + 3] for command in commands
                              if command[command.index('--region') + 1] == 'us-west-1'
                              and command[command.index('--region') + 3] in ('delete-stack', 'wait', 'deploy')]
                self.assertEqual(operations, ['delete-stack', 'wait', 'deploy'] if removed else ['deploy'])
                self.assertEqual('removing the gate stack whose first create failed' in output.getvalue(), removed)

    def scaler_policy_count(self, regions: int) -> int:
        """The managed policies attached to the scaler user when gates run in this many regions."""
        home = ledger.mapping(ledger.mapping(cast(object, json.loads(deploy.TEMPLATE.read_text())))['Resources'])
        def users(row: object) -> list[object]:
            return list(cast(list[object], ledger.mapping(row).get('Users', [])))
        attached = [name for name, row in home.items() if ledger.text(ledger.mapping(row), 'Type') == 'AWS::IAM::ManagedPolicy'
                    and {'Ref': 'ScalerUser'} in users(ledger.mapping(row)['Properties'])]
        self.assertEqual(sorted(attached), ['GateGpuTrialScalerPolicy', 'GateImageReadScalerPolicy', 'GateScalerPolicy'])
        def block_users(row: object) -> list[object]:
            definition = ledger.mapping(ledger.mapping(ledger.mapping(row)['Properties'])['Definition'])
            return users(definition.get('IamActionDefinition', {}))
        blocks = [row for row in home.values() if ledger.text(ledger.mapping(row), 'Type') == 'AWS::Budgets::BudgetsAction'
                  and {'Ref': 'ScalerUser'} in block_users(row)]
        regional = [row for row in ledger.mapping(deploy.region_gate_template()['Resources']).values()
                    if ledger.text(ledger.mapping(row), 'Type') in ('AWS::IAM::ManagedPolicy', 'AWS::IAM::Policy')]
        return len(attached) + len(blocks) + len(regional) * (regions - 1)

    def test_scaler_user_keeps_three_gate_policies_and_the_budget_block_in_every_region_count(self) -> None:
        gates = conf.read(self.root / 'cloud_gate.conf')
        for key in ('regions', 'spot_candidate_regions'):
            with self.subTest(regions=len(gates.words(key))):
                # AWS attaches at most 10 managed policies to one IAM user; the budget block needs a free slot.
                self.assertEqual(self.scaler_policy_count(len(gates.words(key))), 4)

    def test_gate_scaler_policy_for_every_candidate_region_fits_the_managed_policy_size(self) -> None:
        gates = conf.read(self.root / 'cloud_gate.conf')
        regions = gates.words('spot_candidate_regions')
        owner = QUOTA_PLAN_KEY.owner
        deployment = 'd' * 32
        settings = replace(aws_config.read_deployment_settings(self.settings), region=regions[0],
                           ami_id='ami-' + 'f' * 17, vpc_id='vpc-' + 'f' * 17)
        networks = [deploy.RegionalNetwork(region, settings.vpc_id, [], settings.ami_id) for region in regions[1:]]
        gpu_types = list(machines.listed('gpu', gates, list_name='test_machines'))
        parameters = deploy.gate_parameters(settings, gates, owner.partition, owner.account, deployment,
                                            networks, gpu_types)
        parameters['DeploymentId'] = deployment
        deploy.allow_cpu_gate_images(parameters, owner.partition, dict.fromkeys(regions, 'ami-' + 'a' * 17))
        transition = parameters.copy()
        deploy.allow_cpu_gate_images(transition, owner.partition, dict.fromkeys(regions, 'ami-' + 'b' * 17))
        template = ledger.mapping(cast(object, json.loads(deploy.TEMPLATE.read_text())))
        unexpected_aws = mock.Mock(side_effect=AssertionError('Unexpected AWS call'))
        plan = plan_run.PlanRun(lambda: QUOTA_PLAN_KEY, unexpected_aws, unexpected_aws)
        for phase, values in (('current', parameters), ('transition', transition)):
            documents, _ = plan.gate_policy_documents(settings.region, settings.scaler_user_name, template, values)
            for name, document in zip(plan_run.GATE_SCALER_POLICY_IDS, documents, strict=True):
                with self.subTest(phase=phase, policy=name):
                    self.assertLessEqual(len(document), 6144)

    def test_gate_scaler_image_reads_use_only_the_configured_candidate_regions(self) -> None:
        gates = conf.read(self.root / 'cloud_gate.conf')
        regions = list(dict.fromkeys(gates.words('spot_candidate_regions')))
        settings = aws_config.read_deployment_settings(self.settings)
        parameters = deploy.gate_parameters(settings, gates, 'aws', '1' * 12, 'd' * 32, [], [])
        refs = {'GateImageReadRegions': parameters['GateImageReadRegions'].split(',')}
        template = ledger.mapping(cast(object, json.loads(deploy.TEMPLATE.read_text())))
        resources = ledger.mapping(template['Resources'])
        properties = ledger.mapping(ledger.mapping(resources['GateImageReadScalerPolicy'])['Properties'])
        statements = ledger.rows(ledger.mapping(properties['PolicyDocument']), 'Statement')
        actions = ['ec2:DescribeImages', 'ec2:DescribeSnapshots']
        statement, = (row for row in statements if 'Fn::If' not in row and any(
            fnmatchcase(action, pattern) for action in actions
            for pattern in cast(list[str], row['Action'])))
        grant = ledger.mapping(plan_run.resolve_template(statement, refs, {}))
        self.assertEqual(grant, {'Effect': 'Allow', 'Action': actions, 'Resource': '*',
                                 'Condition': {'StringEquals': {'aws:RequestedRegion': regions}}})
        condition = ledger.mapping(ledger.mapping(grant['Condition'])['StringEquals'])
        self.assertNotIn('ap-southeast-2', cast(list[str], condition['aws:RequestedRegion']))

    def test_gate_scaler_image_reads_omit_a_candidate_word_with_a_comma(self) -> None:
        settings = aws_config.read_deployment_settings(self.settings)
        path = self.root / 'cloud_gate.conf'
        for words, expected in (('us-east-2 eu-west-1,us-west-2', 'us-east-2'), ('eu-west-1,us-west-2', '')):
            with self.subTest(words=words):
                text_setting(path, 'spot_candidate_regions', words)
                parameters = deploy.gate_parameters(settings, conf.read(path), 'aws', '1' * 12, 'd' * 32, [], [])
                self.assertEqual(parameters['GateImageReadRegions'], expected)

    def test_regional_image_uses_matching_name_without_copy(self) -> None:
        subject = self.deployment()
        for release in ('fixture-nixos', 'nixos-cpu-gate-fixture'):
            with self.subTest(release=release):
                calls: list[list[str]] = []
                def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
                    args = list(arguments)
                    calls.append(args)
                    home = args[args.index('--region') + 1] == 'us-east-2'
                    image = {'ImageId': 'ami-home' if home else 'ami-west', 'Name': release,
                             'OwnerId': 'fixture-owner'}
                    return subprocess.CompletedProcess(args, 0, json.dumps({'Images': [image]}), '')
                records = self.state / 'regional-images.json'
                if release.startswith('nixos-cpu-gate-'):
                    write_text_atomic(records, json.dumps({'us-west-2:ami-former-home': {
                        'region': 'us-west-2', 'image': 'ami-west', 'cpu_gate': True, 'snapshots': ['snap-west'],
                    }}))
                api = aws_target.AwsCli('fixture', 'us-east-2', 1, execute=execute)
                settings = aws_config.read_deployment_settings(self.settings)
                self.assertEqual(subject.regional_image(api, settings, 'us-west-2'), 'ami-west')
                self.assertFalse(any('copy-image' in command for command in calls))
                if release.startswith('nixos-cpu-gate-'):
                    self.assertEqual(remote.read_record(records), {f'us-west-2:{settings.ami_id}': {
                        'region': 'us-west-2', 'image': 'ami-west', 'cpu_gate': True,
                        'release': release, 'snapshots': ['snap-west'],
                    }})

    def test_regional_network_refuses_missing_default_vpc(self) -> None:
        subject = self.deployment()
        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(arguments, 0, '{"Vpcs": []}', '')
        with self.assertRaisesRegex(deploy.DeploymentRefused, 'us-west-2: no default VPC'):
            _ = subject.regional_network(aws_target.AwsCli('fixture', 'us-east-2', 1, execute=execute),
                aws_config.read_deployment_settings(self.settings), 'us-west-2')

    def test_regional_network_refuses_no_public_subnet(self) -> None:
        subject = self.deployment()
        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            args = list(arguments)
            reply: dict[str, object] = {'Vpcs': [{'VpcId': 'vpc-fixture'}]}
            if 'describe-route-tables' in args:
                reply = {'RouteTables': []}
            elif 'describe-subnets' in args:
                reply = {'Subnets': [{'SubnetId': 'subnet-fixture', 'AvailabilityZone': 'us-west-2a', 'State': 'available'}]}
            return subprocess.CompletedProcess(args, 0, json.dumps(reply), '')
        with self.assertRaisesRegex(deploy.DeploymentRefused, 'no available public subnet'):
            _ = subject.regional_network(aws_target.AwsCli('fixture', 'us-east-2', 1, execute=execute),
                aws_config.read_deployment_settings(self.settings), 'us-west-2')

    def test_regional_image_cleanup_recovers_after_deregistration_record_failure(self) -> None:
        from scripts.aws_target import teardown
        path = self.state / 'regional-images.json'
        _ = path.write_text(json.dumps({'copy': {'region': 'us-west-2', 'image': 'ami-west', 'name': 'west-image'}}))
        approval = teardown.ImageRemovalList(frozenset(('west-image',)))
        deleted = False
        snapshots: list[str] = []
        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            nonlocal deleted
            args = list(arguments)
            reply: dict[str, object] = {}
            error = ''
            if 'describe-images' in args:
                reply = {'Images': [{'BlockDeviceMappings': [{'Ebs': {'SnapshotId': 'snap-west'}}]}]}
            elif 'deregister-image' in args:
                if deleted:
                    error = 'InvalidAMIID.NotFound'
                deleted = True
            elif 'delete-snapshot' in args:
                snapshots.append(args[args.index('--snapshot-id') + 1])
            return subprocess.CompletedProcess(args, int(bool(error)), json.dumps(reply), error)
        api = aws_target.AwsCli('fixture', 'us-east-2', 1, execute=execute)
        write = write_text_atomic
        def fail_record(destination: Path, text: str) -> None:
            if 'deregistered' in text:
                raise OSError('fixture record failure')
            write(destination, text)
        with mock.patch.object(teardown, 'write_text_atomic', side_effect=fail_record):
            with self.assertRaisesRegex(OSError, 'fixture record failure'):
                _ = teardown.remove_regional_gates(api, self.state, approval)
        self.assertTrue(deleted)
        self.assertTrue(teardown.remove_regional_gates(api, self.state, approval))
        self.assertEqual(snapshots, ['snap-west'])
        self.assertFalse(teardown.remove_regional_gates(api, self.state))

    def retirement_fixture(self, *retired: str, fault: str = '') -> RegionalRetirementAws:
        text_setting(self.root / 'cloud_gate.conf', 'regions', 'us-east-1 us-west-2')
        kept = ('us-west-2',)
        names = {region: f'fixture-build-gates-{region}' for region in (*retired, *kept)}
        if fault == 'home':
            names[retired[-1]] = 'fixture-build'
        digests = {region: {'StackId': RegionalRetirementAws.stack_id(region),
                            'digest': 'b' * 64, 'LastUpdatedTime': None} for region in names}
        if fault == 'digest-only':
            del names[retired[-1]]
        if fault == 'missing-digest':
            del digests[retired[-1]]
        manifest = {'regions': [{'region': region} for region in ('us-east-1', *kept)]}
        home = {'stack_id': 'arn:aws:cloudformation:us-east-1:123456789012:stack/fixture-build/fixture'}
        for file, record in (('regional-stacks.json', names), ('regional-stack-digests.json', digests),
                             ('gate-deployment.json', manifest), ('deployment.json', home)):
            write_text_atomic(self.state / file, json.dumps(record))
        return RegionalRetirementAws(retired, fault)

    def run_retirement(self, cloud: RegionalRetirementAws, *flags: str) -> tuple[int, str, str]:
        def run(arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
            with account_stack_lock(self.state) as access:
                self.assertIs(access, file_lock.LockResult.BUSY)
            return cloud.run(arguments, **options)

        process = SimpleNamespace(**{**cast(Mapping[str, object], vars(subprocess)), 'run': run})
        command = ['deploy.py', 'retire-gate-regions', '--settings', str(self.settings), *flags]
        with (mock.patch.object(aws_cli, 'subprocess', process), mock.patch.object(sys, 'argv', command),
              redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors):
            result = deploy.main()
        return result, output.getvalue(), errors.getvalue()

    def test_retire_gate_regions_deletes_verified_stacks_and_reports_storage(self) -> None:
        retired = ('ap-northeast-1', 'sa-east-1')
        cloud = self.retirement_fixture(*retired)
        result, output, errors = self.run_retirement(cloud, '--approve-destroy')
        self.assertEqual(result, 0, errors)
        self.assertEqual(output.splitlines()[0], 'Retire gate regions: ap-northeast-1, sa-east-1')
        self.assertEqual(cloud.deletes, [cloud.stack_id(region) for region in retired])
        self.assertEqual(cloud.deletes, cloud.waits)
        first_delete = next(index for index, call in enumerate(cloud.calls) if call[1] == 'delete-stack')
        storage = (('ap-northeast-1', 1, {'gp3': 1}, {'gp3': 24}),
                   ('sa-east-1', 3, {'gp3': 2, 'io2': 1}, {'gp3': 64, 'io2': 128}))
        for region, total, counts, gib in storage:
            self.assertIn((region, 'list-stack-resources'), cloud.calls[:first_delete])
            self.assertIn((region, 'list-buckets'), cloud.calls[:first_delete])
            for phase, logs in (('before delete', 1), ('after delete', 0)):
                prefix = f'{region}: {phase} '
                line = next(line for line in output.splitlines() if line.startswith(prefix))
                self.assertEqual(cast(object, json.loads(line.removeprefix(prefix))), {
                    'snapshots_by_tier': {'archive': 1, 'standard': 1}, 'volumes': total,
                    'volume_count_by_type': counts, 'volume_gib_by_type': gib, 'log_groups': logs,
                    'log_stored_bytes': 123 if logs else 0, 'general_purpose_buckets': 1,
                })
            self.assertIn(f'{region}: DELETE_COMPLETE', output)
        self.assertNotRegex(output + errors, r'arn:|123456789012|sg-fixture|private-fixture')
        for name in ('regional-stacks.json', 'regional-stack-digests.json'):
            self.assertEqual(set(remote.read_record(self.state / name)), {'us-west-2'})

    def test_retire_gate_regions_refuses_all_deletes_when_preflight_fails(self) -> None:
        for fault, reason in (('resource', 'resource outside'), ('template', 'resource outside'),
                              ('template-text', 'must be a JSON object'),
                              ('home', 'regional gate stack'), ('account', 'saved build account'),
                              ('digest-only', 'requires DELETE_COMPLETE'), ('missing-digest', 'StackId is missing'),
                              ('replaced', 'different StackId'), ('instance', 'gate instance'),
                              ('spot', 'Spot request'), ('storage', 'AccessDenied')):
            with self.subTest(fault=fault):
                cloud = self.retirement_fixture('ap-northeast-1', 'sa-east-1', fault=fault)
                records = [self.state / name for name in ('regional-stacks.json', 'regional-stack-digests.json')]
                before = [path.read_bytes() for path in records]
                result, output, errors = self.run_retirement(cloud, '--approve-destroy')
                self.assertEqual(result, 1, output + errors)
                self.assertIn(reason, errors)
                self.assertEqual(cloud.deletes, [])
                self.assertEqual([path.read_bytes() for path in records], before)
                if fault == 'account':
                    self.assertEqual(cloud.calls, [('us-east-1', 'get-caller-identity')])

    def test_retire_gate_regions_resumes_when_deletion_or_storage_read_is_incomplete(self) -> None:
        retired = ('ap-northeast-1', 'sa-east-1')
        names, digests = 'regional-stacks.json', 'regional-stack-digests.json'
        kept = {'us-west-2'}
        pending_records = kept | {'sa-east-1'}
        cases = (
            ('unconfirmed', '', 'did not confirm DELETE_COMPLETE', pending_records, pending_records),
            ('after-storage', '', 'after delete storage read failed', pending_records, pending_records),
            ('before-publish', names, 'interrupted', pending_records, pending_records),
            ('after-publish', names, 'durability unconfirmed', kept, pending_records),
            ('before-publish', digests, 'interrupted', kept, pending_records),
            ('after-publish', digests, 'durability unconfirmed', kept, kept),
        )
        for fault, record, reason, saved_names, saved_digests in cases:
            with self.subTest(fault=fault, record=record):
                cloud = self.retirement_fixture(*retired, fault=fault)

                def stop_before_publish() -> None:
                    raise KeyboardInterrupt

                def fail_sync(folder: Path) -> None:
                    raise OSError(f'Fixture could not sync {folder.name}')

                def write(path: Path, data: str, *, new_file_mode: int) -> None:
                    if path.name != record or retired[-1] in ledger.mapping(cast(object, json.loads(data))):
                        write_text_atomic(path, data, new_file_mode=new_file_mode)
                    elif fault == 'before-publish':
                        write_text_atomic(path, data, new_file_mode=new_file_mode, before_replace=stop_before_publish)
                    else:
                        with mock.patch.object(atomic_file, 'sync_folder', fail_sync):
                            write_text_atomic(path, data, new_file_mode=new_file_mode)

                with mock.patch.object(gate_retirement, 'write_text_atomic', write):
                    result, output, errors = self.run_retirement(cloud, '--approve-destroy')
                self.assertEqual(result, 1)
                self.assertIn('Retired regions done: ap-northeast-1', output)
                pending = 'sa-east-1' if fault == 'unconfirmed' else 'none'
                self.assertIn(f'Retired regions not done: {pending}', output)
                self.assertIn(reason, errors)
                self.assertEqual(set(remote.read_record(self.state / names)), saved_names)
                self.assertEqual(set(remote.read_record(self.state / digests)), saved_digests)
                cloud.fault = ''
                result, output, errors = self.run_retirement(cloud, '--approve-destroy')
                self.assertEqual(result, 0, output + errors)
                self.assertEqual(cloud.deletes, [cloud.stack_id(region) for region in retired])
                waits = (*retired, 'sa-east-1') if fault == 'unconfirmed' else retired
                self.assertEqual(cloud.waits, [cloud.stack_id(region) for region in waits])
                for name in (names, digests):
                    self.assertEqual(set(remote.read_record(self.state / name)), kept)

    def test_retire_gate_regions_requires_destroy_approval_and_skips_an_empty_set(self) -> None:
        cloud = self.retirement_fixture('ap-northeast-1')
        result, output, errors = self.run_retirement(cloud)
        self.assertEqual(result, 0, errors)
        self.assertIn('Retire gate regions: ap-northeast-1', output)
        self.assertIn('--approve-destroy', output)
        self.assertEqual(cloud.calls, [])
        cloud = self.retirement_fixture()
        result, output, errors = self.run_retirement(cloud, '--approve-destroy')
        self.assertEqual(result, 0, errors)
        self.assertEqual(output, 'Retire gate regions: none\n')
        self.assertEqual(cloud.calls, [])

    def test_down_removes_regional_stack_and_copied_image_before_snapshot(self) -> None:
        from scripts.aws_target import teardown
        text_setting(self.root / 'cloud_gate.conf', 'regions', 'us-east-2 us-west-2')
        cloud_gate_record = {'deployment_id': 'fixture', 'regions': [{'region': 'us-east-2'},
            {'region': 'us-west-2', 'stack': 'fixture-gates-us-west-2'}]}
        _ = (self.state / 'gate-deployment.json').write_text(json.dumps(cloud_gate_record))
        _ = (self.state / 'regional-images.json').write_text(json.dumps({
            'copy': {'region': 'us-west-2', 'image': 'ami-west', 'name': 'west-image'}}))
        approval = teardown.ImageRemovalList(frozenset(('west-image',)))
        calls: list[list[str]] = []
        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            args = list(arguments)
            calls.append(args)
            reply: dict[str, object] = {'Reservations': []}
            if 'describe-instances' in args and args[args.index('--region') + 1] == 'us-west-2':
                reply = {'Reservations': [{'Instances': [{'InstanceId': 'i-fixture-west'}]}]}
            if 'describe-images' in args:
                reply = {'Images': [{'BlockDeviceMappings': [{'Ebs': {'SnapshotId': 'snap-west'}}]}]}
            return subprocess.CompletedProcess(args, 0, json.dumps(reply), '')
        api = aws_target.AwsCli('fixture', 'us-east-2', 1, execute=execute)
        self.assertTrue(teardown.remove_regional_gates(api, self.state, approval))
        operations = [command[command.index('--region') + 3] for command in calls]
        self.assertLess(operations.index('terminate-instances'), operations.index('wait'))
        self.assertLess(operations.index('wait'), operations.index('delete-stack'))
        self.assertLess(operations.index('delete-stack'), operations.index('deregister-image'))
        self.assertLess(operations.index('deregister-image'), operations.index('delete-snapshot'))
        sweeps = [command for command in calls if 'describe-instances' in command]
        self.assertEqual([command[command.index('--region') + 1] for command in sweeps], ['us-east-2', 'us-west-2'])
        self.assertTrue(all(command[command.index('--region') + 1] == 'us-west-2' for command in calls if command not in sweeps))
        self.assertFalse(teardown.remove_regional_gates(api, self.state))


    def test_gate_stack_updates_print_named_start_and_done_lines(self) -> None:
        image_titles = ('switching gates to the official image', 'removing the old image permission')
        for command, titles in (('up', ('updating the stack',)), ('remove-images', image_titles)):
            with self.subTest(command=command):
                if command == 'up':
                    subject, _ = self.gate_fixture()
                    with redirect_stdout(StringIO()) as output:
                        self.assertFalse(subject.gate_up(approve_resources=True))
                else:
                    subject, _ = self.gate_image_fixture()
                    with redirect_stdout(StringIO()) as output:
                        self.assertTrue(subject.remove_images(approve_destroy=True))
                lines = output.getvalue().splitlines()
                for title in titles:
                    progress = [line for line in lines if line.startswith(f'{command}: {title}')]
                    self.assertEqual(len(progress), 2)
                    self.assertEqual(progress[0], f'{command}: {title} (can take several minutes)')
                    self.assertRegex(progress[1], '^' + re.escape(f'{command}: {title}') + r' done in \d+ s$')

    def test_gate_up_grants_every_cpu_type(self) -> None:
        subject, commands = self.gate_fixture()
        text_setting(self.root / 'cloud_gate.conf', 'machines', 'm7a.8xlarge cpu 32, c7a.4xlarge cpu 16')
        with redirect_stdout(StringIO()) as output:
            self.assertFalse(subject.gate_up(approve_resources=True))
        self.assertEqual(output.getvalue().splitlines()[-2:], [
            'CPU gate image: us-east-2: none (no registration: run the image step)',
            'CPU gate images: 0 of 1 regions'])
        arguments = next(args for args in commands if 'create-change-set' in args)
        parameters = ledger.rows({'rows': cast(object, json.loads(arguments[arguments.index('--parameters') + 1]))}, 'rows')
        by_name = {ledger.text(row, 'ParameterKey'): row for row in parameters}
        self.assertEqual(by_name['GateInstanceTypes']['ParameterValue'], 'm7a.8xlarge,c7a.4xlarge')
        self.assertEqual(remote.read_record(self.state / 'gate-deployment.json')['instance_types'],
                         ['m7a.8xlarge', 'c7a.4xlarge'])

    def test_gate_up_refuses_if_only_the_regional_image_record_lists_a_cpu_image(self) -> None:
        subject, commands = self.gate_fixture()
        images = self.state / 'regional-images.json'
        write_text_atomic(images, json.dumps({'old': {'region': 'us-east-2', 'image': 'ami-old',
            'cpu_gate': True, 'release': 'nixos-cpu-gate-old', 'snapshots': ['snap-old']}}))
        before = images.read_bytes()
        with (redirect_stdout(StringIO()) as output,
              self.assertRaisesRegex(deploy.DeploymentRefused, 'no registration.*gate-image.*--image-removal-list')):
            _ = subject.gate_up(approve_resources=True)
        self.assertNotIn('kept:', output.getvalue())
        self.assertEqual(output.getvalue().splitlines()[-2:], [
            'CPU gate image: us-east-2: none (no registration: run the image step)',
            'CPU gate images: 0 of 1 regions'])
        self.assertEqual(images.read_bytes(), before)
        self.assertFalse((self.state / 'gate-deployment.json').exists())
        self.assertEqual(commands, [])

    def test_gate_up_refuses_a_pending_cpu_copy_without_registration(self) -> None:
        subject, commands = self.gate_fixture()
        west = 'us-west-2'
        text_setting(self.root / 'cloud_gate.conf', 'regions', f'us-east-2 {west}')
        images = self.state / 'regional-images.json'
        write_text_atomic(images, json.dumps({'pending': {'region': west, 'copy_token': 'fixture-token',
            'cpu_gate': True, 'release': 'nixos-cpu-gate-pending'}}))
        before = images.read_bytes()
        with (redirect_stdout(StringIO()) as output,
              self.assertRaisesRegex(deploy.DeploymentRefused, west + ': no registration.*--image-removal-list')):
            _ = subject.gate_up(approve_resources=True)
        self.assertNotIn('kept:', output.getvalue())
        self.assertEqual(images.read_bytes(), before)
        self.assertFalse((self.state / 'gate-deployment.json').exists())
        self.assertEqual(commands, [])

    def test_gate_up_refuses_to_drop_a_cpu_image_without_its_name_on_the_list(self) -> None:
        subject, commands = self.gate_fixture()
        manifest = self.state / 'gate-deployment.json'
        registration = self.state / deploy.CPU_GATE_IMAGE_STATE
        manifest_data = {'regions': [{'region': 'us-east-2', 'cpu_image': 'ami-old'}]}
        write_text_atomic(manifest, json.dumps(manifest_data))
        write_text_atomic(self.state / 'regional-images.json', json.dumps({'old': {
            'region': 'us-east-2', 'image': 'ami-old', 'release': 'nixos-cpu-gate-old', 'cpu_gate': True}}))
        before = len(commands)
        for reason in ('no registration', 'packages differ from the live list'):
            with self.subTest(reason=reason), redirect_stdout(StringIO()) as output:
                subject.image_removal = teardown.ImageRemovalList()
                if reason.startswith('packages'):
                    write_text_atomic(registration, json.dumps({'image': 'ami-old', 'name': 'nixos-cpu-gate-old',
                        'tools': {'revision': 'f' * 40, 'packages': ['old-packages']}}))
                with self.assertRaisesRegex(deploy.DeploymentRefused, reason + '.*gate-image.*--image-removal-list'):
                    _ = subject.gate_up(approve_resources=True)
                self.assertNotIn('kept:', output.getvalue())
        self.assertEqual(len(commands), before)
        self.assertEqual(remote.read_record(manifest), manifest_data)

    def test_gate_up_exits_one_when_a_region_has_no_cpu_image(self) -> None:
        east, west = 'us-east-2', 'us-west-2'
        subject, commands = self.gate_fixture(cpu_images=True)
        text_setting(self.root / 'cloud_gate.conf', 'regions', f'{east} {west}')
        network = deploy.RegionalNetwork(west, 'fixture-vpc', [], 'ami-fixture')
        stack: dict[str, object] = {'region': west, 'image': 'ami-fixture', 'subnets': []}
        argv = ['deploy.py', 'up', '--workload', 'gates', '--approve-resources']
        with (mock.patch.object(deploy, 'Deployment', return_value=subject),
              mock.patch.object(deploy, '_refresh_image_page'), mock.patch.object(sys, 'argv', argv),
              mock.patch.object(subject, '_cpu_gate_images', return_value={east: 'ami-fixture-cpu'}),
              mock.patch.object(subject, 'regional_network', return_value=network),
              mock.patch.object(subject, 'regional_gate_stack', return_value=stack),
              mock.patch.object(subject, '_probe_gate_gpu', return_value=True),
              redirect_stdout(StringIO()) as output):
            self.assertEqual(deploy.main(), 1)
        self.assertEqual(output.getvalue().splitlines()[-1],
                         'Deploy failed: us-west-2: no registration: run the image step. Exit code 1.')
        self.assertEqual(output.getvalue().splitlines()[-5:-1], [
            f'CPU gate image: {east}: available',
            f'CPU gate image: {west}: none (no registration: run the image step)',
            'CPU gate images: 1 of 2 regions',
            'Gates still clone the repository: the deploy failed.',
        ])
        self.assertNotIn('cloud-gate: the stacks and images are ready', output.getvalue())
        self.assertNotIn('kept:', output.getvalue())
        self.assertFalse(any('deregister-image' in args or 'delete-snapshot' in args for args in commands))

    def test_gate_up_keeps_the_snapshot_price_for_an_image_only_in_the_launch_record(self) -> None:
        subject, _ = self.gate_fixture(cpu_images=True)
        region = 'us-east-2'
        release = 'nixos-cpu-gate-old'
        write_text_atomic(self.state / 'gate-deployment.json', json.dumps({
            'regions': [{'region': region, 'cpu_image': 'ami-old'}]}))
        price = teardown.cpu_snapshot_cost_name(region, release)
        teardown.record_cpu_snapshot_costs(self.state, subject.clock, {price: Decimal('0.40')})
        self.set_clock(self.now + 1)
        with mock.patch.object(teardown, 'saved_image_name', return_value=release):
            output = self.gate_command(subject, 0)
        inventory = ledger.CostLedger(self.state).read_snapshot().inventories[-1]
        costs = {row.name: row.usd_per_month for row in inventory.resources}
        self.assertEqual(costs.get(price), Decimal('0.40'))
        saved = remote.read_record(self.state / 'regional-images.json')
        self.assertEqual(ledger.mapping(saved[f'{region}:ami-old'])['release'], release)
        self.assertIn(f'{region}: {release} stays', output)

    def test_gate_up_names_the_region_of_a_cpu_image_failure(self) -> None:
        subject, _ = self.gate_fixture()
        east, west = 'us-east-2', 'us-west-2'
        text_setting(self.root / 'cloud_gate.conf', 'regions', f'{east} {west}')
        _, name, tools = self.cpu_gate_artifact()
        write_text_atomic(self.state / deploy.CPU_GATE_IMAGE_STATE, json.dumps({
            'image': 'ami-new', 'name': name, 'tools': tools}))
        root = aws_config.read_deployment_settings(self.settings).root_device_name
        source = {'Name': name, 'Architecture': 'x86_64', 'VirtualizationType': 'hvm', 'RootDeviceName': root,
                  'BlockDeviceMappings': [{'DeviceName': root, 'Ebs': {'SnapshotId': 'snap-new', 'VolumeSize': 20}}]}
        missing = deploy.DeploymentRefused('EC2 did not confirm the registered CPU gate image')
        copy = aws_target.AwsUnavailable('An error occurred (CopyFailed) when calling the CopyImage operation: copy failed')
        for region, failure in ((east, missing), (west, copy), (west, aws_target.AwsUnavailable('image wait failed'))):
            with (self.subTest(reason=str(failure)),
                  mock.patch.object(subject, '_cpu_gate_source', return_value=source,
                                    side_effect=missing if region == east else None),
                  mock.patch.object(deploy, 'check_cpu_gate_copy_cost', return_value=dict.fromkeys((east, west), Decimal('0.40'))),
                  mock.patch.object(subject, 'regional_image', side_effect=failure)):
                output = self.gate_command(subject, 1)
                verdict = output.splitlines()[-1]
                self.assertIn(str(failure), verdict)
                self.assertEqual(verdict.count(region), 1, verdict)

    def test_gate_up_switches_cpu_images_and_reuses_the_previous_release(self) -> None:
        subject, commands = self.gate_fixture()
        east, west = 'us-east-2', 'us-west-2'
        text_setting(self.root / 'cloud_gate.conf', 'regions', f'{east} {west}')
        result, old, tools = self.cpu_gate_artifact()
        new = 'nixos-cpu-gate-new'
        manifest = self.state / 'gate-deployment.json'
        records = self.state / 'regional-images.json'
        registration = self.state / deploy.CPU_GATE_IMAGE_STATE
        write_text_atomic(registration, json.dumps({'image': 'ami-new-east', 'name': new, 'tools': tools}))
        write_text_atomic(manifest, json.dumps({'cpu_gate_packages': tools['packages'], 'regions': [
            {'region': east, 'cpu_image': 'ami-old-east'}, {'region': west, 'cpu_image': 'ami-old-west'}]}))
        previous = {f'{region}:ami-old-east': {'region': region, 'image': 'ami-old-' + suffix, 'cpu_gate': True,
                    'release': old, 'snapshots': ['snap-old-' + suffix]} for region, suffix in ((east, 'east'), (west, 'west'))}
        write_text_atomic(records, json.dumps(previous))
        rates = {teardown.cpu_snapshot_cost_name(region, old): Decimal('0.40') for region in (east, west)}
        teardown.record_cpu_snapshot_costs(self.state, subject.clock, rates)

        def advance(seconds: float) -> None:
            self.set_clock(self.now + math.ceil(seconds))

        subject.pause = advance
        root = aws_config.read_deployment_settings(self.settings).root_device_name
        base = self.gate_admin_api
        assert base is not None
        operations: list[str] = []

        def execute(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float, check: bool,
                    env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            args = list(arguments)
            region = args[args.index('--region') + 1]
            operation = args[args.index('--region') + 3]
            operations.append(operation)
            reply: dict[str, object]
            if operation == 'describe-images':
                matches: list[dict[str, object]] = []
                for name, label in ((old, 'old'), (new, 'new')):
                    suffix = label + ('-east' if region == east else '-west')
                    if 'ami-' + suffix not in args and 'Name=name,Values=' + name not in args:
                        continue
                    if region == west and name == new and 'copy-image' not in operations:
                        continue
                    matches.append({'ImageId': 'ami-' + suffix, 'Name': name, 'OwnerId': 'fixture-account',
                        'State': 'available', 'Description': deploy.cpu_gate_image_description(tools),
                        'Architecture': 'x86_64', 'VirtualizationType': 'hvm', 'RootDeviceName': root,
                        'BlockDeviceMappings': [{'DeviceName': root, 'Ebs': {'SnapshotId': 'snap-' + suffix, 'VolumeSize': 20}}]})
                reply = {'Images': matches}
            elif operation == 'copy-image':
                self.assertEqual(args[args.index('--source-image-id') + 1], 'ami-new-east')
                reply = {'ImageId': 'ami-new-west'}
            elif operation == 'describe-snapshots':
                reply = {'Snapshots': [{'SnapshotId': args[args.index('--snapshot-ids') + 1], 'State': 'completed',
                                        'StorageTier': 'standard', 'FullSnapshotSizeInBytes': 10 * 2**30}]}
            elif operation == 'get-products':
                priced = next(arg.rsplit('=', 1)[1] for arg in args if 'Field=regionCode' in arg)
                reply = self.cpu_snapshot_quote(priced, '0.04')
            else:
                return base.execute(args, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)
            return subprocess.CompletedProcess(args, 0, json.dumps(reply), '')

        api = aws_target.AwsCli('build-admin', east, 1, execute=execute)
        network = deploy.RegionalNetwork(west, 'fixture-vpc', [], 'ami-official-west')
        with (mock.patch.object(subject, '_api', return_value=api),
              mock.patch.object(subject, 'regional_network', return_value=network),
              mock.patch.object(subject, '_probe_gate_gpu', return_value=True)):
            for selected, other, label in ((new, old, 'new'), (old, new, 'old')):
                self.set_clock(self.now + 1)
                if selected == old:
                    with redirect_stdout(StringIO()):
                        self.assertTrue(subject.cpu_gate_image(result, approve_resources=True))
                    self.assertEqual(remote.read_record(registration)['image'], 'ami-old-east')
                stack: dict[str, object] = {'region': west, 'image': network.image, 'subnets': []}
                with mock.patch.object(subject, 'regional_gate_stack', return_value=stack):
                    output = self.gate_command(subject, 0)
                self.assertEqual(output.splitlines()[-1], 'Deploy passed.')
                self.assertIn('CPU gate images: 2 of 2 regions', output.splitlines())
                self.assertEqual([row['cpu_image'] for row in ledger.rows(remote.read_record(manifest), 'regions')],
                                 [f'ami-{label}-east', f'ami-{label}-west'])
                saved = remote.read_record(records)
                for key, original in previous.items():
                    self.assertEqual(saved[key], original)
                inventory = ledger.CostLedger(self.state).read_snapshot().inventories[-1]
                costs = {row.name: row.usd_per_month for row in inventory.resources}
                for region in (east, west):
                    self.assertIn(f'CPU gate image: {region}: available', output.splitlines())
                    self.assertEqual(output.count(f'{region}: {selected} in use'), 1)
                    self.assertEqual(output.count(f'{region}: {other} stays'), 1)
                    self.assertEqual(ledger.mapping(saved[f'{region}:ami-new-east'])['release'], new)
                    for release in (new, old):
                        self.assertEqual(costs[teardown.cpu_snapshot_cost_name(region, release)], Decimal('0.40'))
                self.assertEqual(operations.count('copy-image'), 1)
                self.assertFalse({'register-image', 'deregister-image', 'delete-snapshot'} & set(operations))
                self.assertFalse(any('coldsnap' in args[0] for args in commands))

    def test_gate_up_refuses_a_copy_of_another_cpu_image(self) -> None:
        subject, commands = self.gate_fixture(cpu_images=True)
        east, west = 'us-east-2', 'us-west-2'
        text_setting(self.root / 'cloud_gate.conf', 'regions', f'{east} {west}')
        manifest = self.state / 'gate-deployment.json'
        previous = {'regions': [{'region': west, 'cpu_image': 'ami-old'}]}
        write_text_atomic(manifest, json.dumps(previous))
        write_text_atomic(self.state / 'regional-images.json', json.dumps({
            f'{west}:ami-old-source': {'region': west, 'image': 'ami-old', 'release': 'nixos-cpu-gate-old', 'cpu_gate': True},
            f'{west}:ami-fixture-cpu': {'region': west, 'image': 'ami-new-west',
                                        'release': 'nixos-cpu-gate-fixture', 'cpu_gate': True}}))
        with mock.patch.object(subject, '_cpu_gate_images', return_value={east: 'ami-fixture-cpu', west: 'ami-old'}):
            output = self.gate_command(subject, 1)
        self.assertIn(f'Deploy failed: {west}: the region does not use the registered CPU gate image', output)
        self.assertNotIn('Deploy passed.', output)
        self.assertEqual(remote.read_record(manifest), previous)
        self.assertFalse(any('create-change-set' in args for args in commands))

    def test_gate_up_reports_a_selected_cpu_copy_without_a_previous_manifest(self) -> None:
        east, west = 'us-east-2', 'us-west-2'
        subject, commands = self.gate_fixture(cpu_images=True)
        text_setting(self.root / 'cloud_gate.conf', 'regions', f'{east} {west}')
        name = 'nixos-cpu-gate-fixture'
        subject.image_removal = teardown.ImageRemovalList(frozenset((name,)))
        network = deploy.RegionalNetwork(west, 'fixture-vpc', [], 'ami-official-west')
        stack: dict[str, object] = {'region': west, 'image': network.image, 'subnets': []}
        images = self.state / 'regional-images.json'
        write_text_atomic(images, json.dumps({'copy': {
            'region': west, 'image': 'ami-fixture-cpu', 'release': name, 'cpu_gate': True,
        }}))
        manifest = self.state / 'gate-deployment.json'
        self.assertFalse(manifest.exists())
        with (mock.patch.object(subject, 'regional_network', return_value=network),
              mock.patch.object(subject, 'regional_gate_stack', return_value=stack),
              mock.patch.object(subject, '_probe_gate_gpu', return_value=True),
              redirect_stdout(StringIO()) as output):
            self.assertTrue(subject.gate_up(approve_resources=True))
        self.assertEqual([line for line in output.getvalue().splitlines() if f' in {west}:' in line],
                         [f'kept: {name} in {west}: current CPU gate image'])
        self.assertEqual(ledger.rows(remote.read_record(manifest), 'regions')[1]['cpu_image'], 'ami-fixture-cpu')
        self.assertFalse(any('deregister-image' in args or 'delete-snapshot' in args for args in commands))

    def test_gate_trial_commands_change_only_the_home_stack_type_parameter(self) -> None:
        subject = self.deployment()
        configuration = self.root / 'cloud_gate.conf'
        original = configuration.read_bytes()
        stack_id = 'fixture-stack'
        settings = aws_config.read_deployment_settings(self.settings)
        _ = (self.state / 'deployment.json').write_text(json.dumps({'stack_id': stack_id}))
        manifest = self.state / 'gate-deployment.json'
        base = ['m7a.8xlarge', 'm7a.4xlarge', 'fixture-live-type']
        saved: dict[str, object] = {'instance_types': base, 'gpu_instance_types': ['g6.2xlarge'],
            'regions': [{'region': settings.region, 'image': 'ami-home'}, {'region': 'eu-west-1', 'image': 'ami-eu'}],
            'revision': 'fixture-revision'}
        cloud_gate.save(manifest, saved)
        parameters = {'GateInstanceTypes': ','.join(base), 'GateRootGiB': '81', 'VpcId': 'vpc-live',
                      'GateImage': 'ami-home', 'GateGpuInstanceTypes': 'g6.2xlarge'}
        commands: list[str] = []
        desired = ''
        policy_change: dict[str, object] = {'LogicalResourceId': 'GateScalerPolicy', 'Action': 'Modify',
                                            'Replacement': 'False'}

        def execute(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            nonlocal desired
            args = list(arguments)
            self.assertEqual(args[3:6], ['--region', settings.region, 'cloudformation'])
            self.assertEqual(args[args.index('--stack-name') + 1], stack_id)
            operation = args[6]
            commands.append(operation)
            reply: dict[str, object] = {}
            if operation == 'describe-stacks':
                reply = {'Stacks': [{'StackId': stack_id, 'StackStatus': 'UPDATE_COMPLETE', 'Outputs': [],
                    'Parameters': [{'ParameterKey': key, 'ParameterValue': value} for key, value in parameters.items()]}]}
            elif operation == 'create-change-set':
                self.assertIn('--use-previous-template', args)
                self.assertNotIn('--template-body', args)
                rows = ledger.rows({'rows': cast(object, json.loads(args[args.index('--parameters') + 1]))}, 'rows')
                changes = {ledger.text(row, 'ParameterKey'): row for row in rows}
                desired = ledger.text(changes.pop('GateInstanceTypes'), 'ParameterValue')
                self.assertEqual(changes, {key: {'ParameterKey': key, 'UsePreviousValue': True}
                                           for key in parameters if key != 'GateInstanceTypes'})
            elif operation == 'describe-change-set':
                reply = {'Status': 'CREATE_COMPLETE', 'Changes': [{'ResourceChange': policy_change}]}
            elif operation == 'execute-change-set':
                parameters['GateInstanceTypes'] = desired
            else:
                self.assertIn(operation, ('wait', 'delete-change-set'))
            return subprocess.CompletedProcess(args, 0, json.dumps(reply), '')

        _ = self.enterContext(mock.patch.object(subject, '_api',
            return_value=aws_target.AwsCli('fixture-admin', settings.region, 1, execute=execute)))
        expected: list[tuple[list[str], list[str]]] = [
            (['c7a.large', 'c7a.xlarge'], base + ['c7a.large', 'c7a.xlarge']),
            (['c7a.large'], base + ['c7a.large']),
            ([], base),
        ]
        for types, installed in expected:
            with self.subTest(types=types):
                commands.clear()
                arguments = ['deploy.py', 'up', '--workload', 'gates', '--approve-resources', '--trial-instance-types-only']
                for size in types:
                    arguments.extend(('--trial-instance-type', size))
                with (mock.patch.object(sys, 'argv', arguments), mock.patch.object(deploy, 'Deployment', return_value=subject),
                      mock.patch.dict(os.environ)):
                    self.assertEqual(deploy.main(), 0)
                self.assertEqual(commands, ['describe-stacks', 'create-change-set', 'wait', 'describe-change-set',
                                            'execute-change-set', 'wait'])
                self.assertEqual(parameters['GateInstanceTypes'], ','.join(installed))
                updated = remote.read_record(manifest)
                self.assertNotIn('source_tool_paths', updated)
                self.assertEqual(updated, {**saved, 'instance_types': installed})
        policy_change['LogicalResourceId'] = 'GateLaunchTemplate'
        commands.clear()
        with self.assertRaisesRegex(deploy.DeploymentRefused, 'must only modify GateScalerPolicy'):
            subject.gate_trial_types(['c7a.large'], approve_resources=True)
        self.assertNotIn('execute-change-set', commands)
        self.assertEqual(remote.read_record(manifest), saved)
        self.assertEqual(configuration.read_bytes(), original)

    def test_gate_deployment_preserves_rust_parameters_and_records_scoped_resources(self) -> None:
        subject, commands = self.gate_fixture()
        text_setting(self.root / 'cloud_gate.conf', 'spot_candidate_regions', 'us-east-2 eu-west-1')
        before = ledger.CostLedger(self.state).read_snapshot().inventories[-1].resources
        self.assertFalse(subject.gate_up(approve_resources=True))
        arguments = next(args for args in commands if 'create-change-set' in args)
        parameters = ledger.rows({'rows': cast(object, json.loads(arguments[arguments.index('--parameters') + 1]))}, 'rows')
        by_name = {ledger.text(row, 'ParameterKey'): row for row in parameters}
        for key in ('VpcId', 'NotificationEmail'):
            self.assertEqual(by_name[key], {'ParameterKey': key, 'UsePreviousValue': True})
        self.assertEqual(by_name['GateInstanceTypes']['ParameterValue'], 'm7a.8xlarge,m7a.4xlarge')
        self.assertEqual(by_name['GateImageReadRegions']['ParameterValue'], 'us-east-2,eu-west-1')
        self.assertEqual(by_name['GateRootGiB']['ParameterValue'], '40')
        self.assertEqual(by_name['GateSpotMaxPrice']['ParameterValue'], '0.80')
        saved = remote.read_record(self.state / 'gate-deployment.json')
        self.assertEqual(saved['artifact_prefix'], 'artifacts/fixture-role:')
        self.assertEqual(saved['revision'], 'fixture-revision')
        self.assertEqual([row['zone'] for row in ledger.rows(ledger.rows(saved, 'regions')[0], 'subnets')], ['a', 'b'])
        after = ledger.CostLedger(self.state).read_snapshot().inventories[-1].resources
        self.assertEqual(after, before + (ledger.PricedResource('gate-shared', Decimal(1)),))
        self.assertTrue(any('execute-change-set' in args for args in commands))

    def test_gate_setup_grants_the_test_machines_in_list_order(self) -> None:
        subject, commands = self.gate_fixture()
        self.configure_gate(
            'regions=us-east-2\n'
            + 'machines=m7a.8xlarge cpu 32, g4dn.4xlarge gpu 16, c7a.2xlarge cpu 8 off, '
            + 'c7a.4xlarge cpu 16, g6.xlarge gpu 4 off\n'
            + 'test_machines=g6.2xlarge gpu 8, m7a.2xlarge cpu 8, g4dn.2xlarge gpu 8, g4dn.xlarge gpu 4, '
            + 'm7a.xlarge cpu 4 off, g6.4xlarge gpu 16 off')
        standard, gpu = machines.DeploymentGrant.STANDARD, machines.DeploymentGrant.GPU
        changed = {
            standard: machines.MachineSelection('cpu', frozenset(('test_machines',))),
            gpu: machines.MachineSelection('gpu', frozenset(('machines',))),
        }
        for selectors, cpus, gpus in (
            (machines.GRANT_SELECTIONS, ['m7a.8xlarge', 'c7a.2xlarge', 'c7a.4xlarge', 'm7a.2xlarge', 'm7a.xlarge'],
             ['g6.2xlarge', 'g4dn.2xlarge', 'g4dn.xlarge', 'g6.4xlarge']),
            (changed, ['m7a.2xlarge', 'm7a.xlarge'], ['g4dn.4xlarge', 'g6.xlarge']),
        ):
            with self.subTest(selectors=selectors), mock.patch.dict(machines.GRANT_SELECTIONS, selectors):
                commands.clear()
                self.assertFalse(subject.gate_up(approve_resources=True))
                arguments = next(args for args in commands if 'create-change-set' in args)
                raw = cast(object, json.loads(arguments[arguments.index('--parameters') + 1]))
                parameters = {ledger.text(row, 'ParameterKey'): row['ParameterValue']
                              for row in ledger.rows({'rows': raw}, 'rows') if 'ParameterValue' in row}
                manifest = remote.read_record(self.state / 'gate-deployment.json')
                for field, parameter, expected in (
                    (standard, 'GateInstanceTypes', cpus), (gpu, 'GateGpuInstanceTypes', gpus),
                ):
                    self.assertEqual(parameters[parameter], ','.join(expected))
                    self.assertEqual(manifest[field], expected)
                grants = machines_page.assigned_grants(self.state)
                for key, rows in machines_page.read_machine_lists().items():
                    for row in rows:
                        with self.subTest(list_name=key, type=row.name):
                            self.assertEqual(machines_page.has_grant(grants, key, row), row.name in (*cpus, *gpus))

    def test_interrupted_gate_setup_removes_the_previous_pass_before_regional_preparation(self) -> None:
        subject, _commands = self.gate_fixture()
        with redirect_stdout(StringIO()):
            self.assertFalse(subject.gate_up(approve_resources=True))
        self.assertIsInstance(gate_probe.read_record(self.state), gate_probe.GateProbeRecord)
        self.configure_gate('regions=us-east-2 us-west-2')

        def interrupt(*_args: object) -> deploy.RegionalNetwork:
            self.assertFalse((self.state / gate_probe.FILE_NAME).exists())
            raise KeyboardInterrupt

        with (mock.patch.object(subject, 'regional_network', side_effect=interrupt),
              redirect_stdout(StringIO()), self.assertRaises(KeyboardInterrupt)):
            _ = subject.gate_up(approve_resources=True)
        self.assertIs(gate_probe.read_record(self.state), gate_probe.ProbeRecordUnavailable.ABSENT)

    def test_gate_setup_proves_each_saved_gpu_type_and_the_result_transfer(self) -> None:
        subject, commands = self.gate_fixture(cpu_images=True)
        self.configure_gate(
            'regions=us-east-2\ntest_machines=g4dn.2xlarge gpu 8, g6.2xlarge gpu 8')
        subject.clock = lambda: self.now + 3 if any('abort-multipart-upload' in args for args in commands) else self.now
        with (mock.patch.dict(os.environ, {'AWS_ACCESS_KEY_ID': 'fixture-admin', 'AWS_PROFILE': 'build-admin'}),
              redirect_stdout(StringIO()) as output):
            self.assertTrue(subject.gate_up(approve_resources=True))

        reports = [line.removeprefix('gate-setup probe: ') for line in output.getvalue().splitlines()
                   if line.startswith('gate-setup probe: ')]
        self.assertEqual(reports, [
            'get-caller-identity: pass (OK)', 'describe-instances: pass (OK)', 'describe-instance-type-offerings: pass (OK)',
            'describe-spot-price-history: pass (OK)', 'get-service-quota: pass (OK)', 'get-cost-and-usage: pass (OK)',
            'run-instances g4dn.2xlarge: pass (test request, no box started)', 'run-instances g6.2xlarge: pass (test request, no box started)',
            'terminate-instances: pass (test request, no box ended)', 'termination us-east-2: pass (permission test, no box ended)',
            'export-credentials: pass (OK)', 'put-object: pass (OK)',
            'list-objects-v2: pass (OK)', 'get-object: pass (OK)', 'put-object inputs: pass (OK)',
            'get-object inputs: pass (OK)',
            'create/abort-multipart-upload: pass (OK)',
        ])
        self.assertLess(output.getvalue().index('cloud-gate: the stacks and images are ready'), output.getvalue().index('gate-setup probe: '))
        saved = remote.read_record(self.state / 'gate-deployment.json')
        recorded = gate_probe.read_record(self.state)
        assert isinstance(recorded, gate_probe.GateProbeRecord)
        self.assertEqual(recorded.deployment_id, saved['deployment_id'])
        self.assertEqual(recorded.ended_at, datetime.fromtimestamp(self.now + 3, UTC))
        self.assertEqual([check.report() for check in recorded.checks], reports)
        self.assertEqual([row for row in recorded.checks if isinstance(row.check, gate_probe.GpuLaunchCheck)], [
            gate_probe.ProbeCheck(gate_probe.GpuLaunchCheck('us-east-2', 'g4dn.2xlarge'),
                                  gate_probe.ProbeVerdict.PASS, gate_probe.ProbeReason.DRY_RUN),
            gate_probe.ProbeCheck(gate_probe.GpuLaunchCheck('us-east-2', 'g6.2xlarge'),
                                  gate_probe.ProbeVerdict.PASS, gate_probe.ProbeReason.DRY_RUN),
        ])
        self.assertEqual((self.state / gate_probe.FILE_NAME).stat().st_mode & 0o777, 0o600)
        launches = self.gpu_probe_launches(commands)
        self.assertEqual([launch['InstanceType'] for launch in launches], saved['gpu_instance_types'])
        for launch in launches:
            self.assertEqual(launch['LaunchTemplate'], {'LaunchTemplateId': 'fixture-template', 'Version': '1'})
            self.assertEqual(launch['ImageId'], 'ami-fixture')
            self.assertEqual((launch['MinCount'], launch['MaxCount']), (1, 1))
            subnet = 'fixture-b' if launch['InstanceType'] == 'g4dn.2xlarge' else 'fixture-a'
            self.assertEqual(launch['NetworkInterfaces'], [{'DeviceIndex': 0, 'SubnetId': subnet,
                                                           'Groups': ['fixture-group'], 'AssociatePublicIpAddress': True}])
            market = ledger.mapping(launch['InstanceMarketOptions'])
            self.assertEqual(market['MarketType'], 'spot')
            options = ledger.mapping(market['SpotOptions'])
            self.assertEqual((options['SpotInstanceType'], options['InstanceInterruptionBehavior']), ('one-time', 'terminate'))
            specs = ledger.rows(launch, 'TagSpecifications')
            self.assertEqual([spec['ResourceType'] for spec in specs], ['instance', 'volume'])
            for spec in specs:
                tags = {ledger.text(tag, 'Key'): tag['Value'] for tag in ledger.rows(spec, 'Tags')}
                self.assertEqual(tags['GateDeployment'], saved['deployment_id'])
                self.assertEqual(tags['Workload'], 'cloud-claude-gate')
                self.assertEqual(tags['GateAttempt'], launch['ClientToken'])
                self.assertEqual(tags['Project'], 'fixture-build')
                self.assertTrue(tags['GpuSizeTrial'])
                self.assertGreater(int(str(tags['ExpiresAt'])), self.now)
        self.assertNotIn('create-tags', [args[6] for args in commands if args[:1] == ['aws'] and '--profile' in args])

    @staticmethod
    def gpu_probe_launches(commands: list[list[str]]) -> list[dict[str, object]]:
        return [ledger.mapping(cast(object, json.loads(args[args.index('--cli-input-json') + 1])))
                for args in commands if 'run-instances' in args]

    def failed_gpu_probe_output(self, operation: str, code: str, *,
                                fault: str = '', advice: str = 'Check the gate scaler permissions and repeat approved setup.') -> str:
        subject, _commands = self.gate_fixture(probe_faults={fault or operation: code}, cpu_images=True)
        argv = ['deploy.py', 'up', '--workload', 'gates', '--approve-resources',
                '--settings', str(self.settings), '--directory', str(self.state)]
        with (mock.patch.object(deploy, 'Deployment', return_value=subject), mock.patch.object(sys, 'argv', argv),
              redirect_stdout(StringIO()) as output):
            self.assertEqual(deploy.main(), 1)
        result = output.getvalue()
        self.assertIn(f'gate-setup probe: {operation}: fail ({code})', result)
        self.assertNotIn('private diagnostic', result)
        guidance = [line for line in result.splitlines() if line.startswith('gate-setup: ')]
        self.assertEqual(guidance[-1], f'gate-setup: {advice}')
        return result

    def test_gate_setup_fails_on_one_refused_gpu_type_and_finishes_the_other_probes(self) -> None:
        path = self.state / gate_probe.FILE_NAME
        _ = path.write_text('previous record')
        path.chmod(0o644)
        output = self.failed_gpu_probe_output('run-instances g4dn.2xlarge', 'UnauthorizedOperation')
        self.assertIn('gate-setup probe: run-instances g6.2xlarge: pass (test request, no box started)', output)
        self.assertIn('gate-setup probe: get-object: pass (OK)', output)
        recorded = gate_probe.read_record(self.state)
        assert isinstance(recorded, gate_probe.GateProbeRecord)
        failures = [check for check in recorded.checks if check.verdict is gate_probe.ProbeVerdict.FAIL]
        self.assertEqual(failures, [
            gate_probe.ProbeCheck(gate_probe.GpuLaunchCheck('us-east-2', 'g4dn.2xlarge'),
                                  gate_probe.ProbeVerdict.FAIL, gate_probe.ProbeReason.CHECK_FAILED),
        ])
        self.assertIs(recorded.checks[-1].check.name, gate_probe.RegionalCheckName.MULTIPART_INPUT)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        raw = path.read_text()
        for private in ('previous record', 'UnauthorizedOperation', 'private diagnostic', 'https://', 'arn:',
                        'fixture-account', 'fixture-bucket', 'fixture-template', 'fixture-group',
                        'fixture-upload', 'ami-fixture', 'i-fixture'):
            with self.subTest(private=private):
                self.assertNotIn(private, raw)

    def test_gate_setup_fails_on_an_s3_403(self) -> None:
        output = self.failed_gpu_probe_output('list-objects-v2', '403')
        self.assertIn('gate-setup probe: get-object: pass (OK)', output)

    def test_gate_setup_fails_on_cost_explorer_denial(self) -> None:
        output = self.failed_gpu_probe_output('get-cost-and-usage', 'AccessDeniedException')
        self.assertIn('gate-setup probe: get-object inputs: pass (OK)', output)
        self.assertEqual(ledger.CostLedger(self.state).read_snapshot().cost_explorer_reads, [self.now])

    def test_gate_setup_counts_cost_explorer_and_skips_it_at_the_daily_limit(self) -> None:
        subject, commands = self.gate_fixture(cpu_images=True)
        self.configure('paid_calls.cost_explorer.daily_limit=2')
        book = ledger.CostLedger(self.state)
        probe_at = int(subject.clock())
        hourly_at = probe_at - 1
        _ = book.refresh_charges(self.settings, hourly_at, lambda _start, _end: ())
        expected = [hourly_at, probe_at]

        def check_count(api: aws_target.AwsCli, start: int, end: int, at: int,
                        read_usd: Decimal) -> tuple[ledger.ChargeRead, ...]:
            self.assertEqual(book.read_snapshot().cost_explorer_reads, expected)
            return aws_target.fetch_account_charges(api, start, end, at, read_usd)

        with (mock.patch.object(deploy, 'fetch_account_charges', side_effect=check_count) as read,
              mock.patch.object(ledger, 'send_read_limit_notice', return_value=True) as notice):
            with redirect_stdout(StringIO()) as first:
                self.assertTrue(subject.gate_up(approve_resources=True), first.getvalue())
            self.assertIn('gate-setup probe: get-cost-and-usage: pass (OK)', first.getvalue())
            with redirect_stdout(StringIO()) as capped:
                self.assertFalse(subject.gate_up(approve_resources=True))
        read.assert_called_once()
        self.assertEqual(sum('get-cost-and-usage' in args for args in commands), 1)
        self.assertEqual(book.read_snapshot().cost_explorer_reads, expected)
        notice.assert_called_once_with(aws_config.read_settings(self.settings), probe_at, 2,
                                       aws_config.MeasurementUnavailable('No account bill was read'))
        self.assertIn('gate-setup probe: get-cost-and-usage: fail '
                      + '(not run. The Cost Explorer daily read limit is reached)', capped.getvalue())
        self.assertIn('gate-setup probe: get-object inputs: pass (OK)', capped.getvalue())

    def test_gate_setup_reserves_its_cost_read_after_utc_midnight(self) -> None:
        subject, commands = self.gate_fixture(cpu_images=True)
        self.costs({'paid_calls.cost_explorer.daily_limit': '1'})
        midnight = self.now - self.now % 86400 + 86400
        self.set_clock(midnight - 1)
        book = ledger.CostLedger(self.state)
        book.probe_charges(self.settings, lambda: midnight - 2, lambda _start, _end, _at, _fee: ())
        execute = subject.execute

        def cross_midnight(arguments: Sequence[str], *, capture_output: bool, text: bool,
                           timeout: float, check: bool, env: dict[str, str] | None = None
                           ) -> subprocess.CompletedProcess[str]:
            if 'get-service-quota' in arguments:
                self.set_clock(midnight + 1)
            return execute(arguments, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)

        subject.execute = cross_midnight
        with redirect_stdout(StringIO()) as output:
            self.assertTrue(subject.gate_up(approve_resources=True), output.getvalue())
        self.assertEqual(book.read_snapshot().cost_explorer_reads, [midnight + 1])
        queries = [args[args.index('--time-period') + 1] for args in commands if 'get-cost-and-usage' in args]
        yesterday = datetime.fromtimestamp(midnight - 86400, UTC).date()
        today = datetime.fromtimestamp(midnight, UTC).date()
        self.assertEqual(queries, [f'Start={yesterday},End={today}'])

    def test_gate_setup_accounts_for_a_failed_cost_read_after_one_page(self) -> None:
        subject, commands = self.gate_fixture(
            probe_faults={'get-cost-and-usage': ('', 'AccessDeniedException')}, cpu_images=True)
        self.costs({'cost_explorer_read_usd': '0.01'})
        page = account_reply

        def paginated_reply(arguments: Sequence[str]) -> dict[str, object]:
            return {**page(arguments), 'NextPageToken': 'second-page'}

        with (mock.patch(__name__ + '.account_reply', side_effect=paginated_reply),
              mock.patch.object(ledger, '_send_cost_notice', return_value=True) as sender,
              mock.patch.object(switch, 'allowed', return_value=True) as allowed,
              mock.patch.object(user_zone, 'user_zone', return_value=UTC),
              redirect_stdout(StringIO()) as output):
            self.assertFalse(subject.gate_up(approve_resources=True))
        queries = [args for args in commands if 'get-cost-and-usage' in args]
        self.assertEqual(len(queries), 2)
        self.assertEqual(queries[1][queries[1].index('--next-page-token') + 1], 'second-page')
        saved = ledger.CostLedger(self.state).read_snapshot()
        self.assertEqual(saved.cost_explorer_reads, [self.now, self.now])
        failure, = saved.charge_read_failures
        self.assertEqual((failure.at, failure.query_usd), (self.now, Decimal('0.02')))
        self.assertIn('AccessDeniedException', failure.reason)
        self.assertEqual(saved.charge_read_notice, ledger.NoChargeReadNotice())
        allowed.assert_not_called()
        sender.assert_not_called()
        self.assertIn('get-cost-and-usage: fail (AccessDeniedException)', output.getvalue())

    def test_gate_setup_reports_the_daily_cost_read_cap_and_utc_reset(self) -> None:
        subject, commands = self.gate_fixture(cpu_images=True)
        self.costs({'paid_calls.cost_explorer.daily_limit': '1'})
        self.set_clock(int(datetime(2026, 1, 16, 23, 59, tzinfo=UTC).timestamp()))
        book = ledger.CostLedger(self.state)
        book.probe_charges(self.settings, lambda: self.now - 1, lambda _start, _end, _at, _fee: ())
        with redirect_stdout(StringIO()) as output:
            self.assertFalse(subject.gate_up(approve_resources=True))
        self.assertFalse(any('get-cost-and-usage' in args for args in commands))
        self.assertEqual(book.read_snapshot().cost_explorer_reads, [self.now - 1])
        self.assertIn('gate-setup probe: get-cost-and-usage: fail '
                      + '(not run. The Cost Explorer daily read limit is reached)', output.getvalue())
        advice = [line for line in output.getvalue().splitlines() if line.startswith('gate-setup: ')]
        self.assertEqual(advice, ['gate-setup: Cost Explorer reached its daily read limit (1). '
                                  + 'The limit resets at 2026-01-17 00:00 UTC.'])

    def test_gate_setup_fails_on_input_get_denial(self) -> None:
        _ = self.failed_gpu_probe_output('get-object inputs', 'AccessDenied')

    def test_gate_setup_fails_on_multipart_abort_denial(self) -> None:
        _ = self.failed_gpu_probe_output('create/abort-multipart-upload', 'AccessDenied', fault='abort-multipart-upload')

    def test_gate_setup_fails_when_scaler_credentials_do_not_export(self) -> None:
        _ = self.failed_gpu_probe_output('export-credentials', 'AccessDenied')

    def test_gate_setup_lists_only_the_exact_result_probe_key(self) -> None:
        subject, commands = self.gate_fixture(cpu_images=True)
        with redirect_stdout(StringIO()) as output:
            self.assertTrue(subject.gate_up(approve_resources=True))
        listed_keys = [args[args.index('--prefix') + 1] for args in commands if 'list-objects-v2' in args]
        self.assertEqual(listed_keys, ['artifacts/gpu-size-trial/setup-probe.json'])
        self.assertIn('list-objects-v2: pass (OK)', output.getvalue())
        self.assertIn('get-object inputs: pass (OK)', output.getvalue())

    def test_gate_setup_skips_dry_run_without_an_offered_subnet(self) -> None:
        size = 'g4dn.2xlarge'
        subject, commands = self.gate_fixture(unoffered_gpu_type=size, cpu_images=True)
        with redirect_stdout(StringIO()) as output:
            self.assertTrue(subject.gate_up(approve_resources=True))
        self.assertIn(f'run-instances {size} unverified. No saved subnet offers this type.', output.getvalue())
        launches = self.gpu_probe_launches(commands)
        self.assertTrue(launches)
        self.assertTrue(all(launch['InstanceType'] != size for launch in launches))
        recorded = gate_probe.read_record(self.state)
        assert isinstance(recorded, gate_probe.GateProbeRecord)
        self.assertIn(gate_probe.ProbeCheck(gate_probe.GpuLaunchCheck('us-east-2', size),
                     gate_probe.ProbeVerdict.UNVERIFIED, gate_probe.ProbeReason.NO_OFFERED_SUBNET), recorded.checks)

    def test_gate_setup_retries_denied_launch_within_the_configured_deadline(self) -> None:
        self.check_gpu_launch_retries(('UnauthorizedOperation', 'DryRunOperation'), [2], success=True)

    def test_gate_setup_stops_retrying_denied_launch_at_the_configured_deadline(self) -> None:
        self.check_gpu_launch_retries(('UnauthorizedOperation',) * 3, [2, 2], success=False)

    def check_gpu_launch_retries(self, codes: tuple[str, ...], expected_waits: list[float], *, success: bool) -> None:
        operation = 'run-instances g4dn.2xlarge'
        subject, commands = self.gate_fixture(probe_faults={operation: codes}, cpu_images=True)
        self.configure_gate(
            'gpu_setup_dry_run_retry_timeout_s=5\ngpu_setup_dry_run_retry_interval_s=2')
        clock = 0.0
        waits: list[float] = []

        def pause(seconds: float) -> None:
            nonlocal clock
            clock += seconds
            waits.append(seconds)

        subject.pause = pause
        with mock.patch.object(time, 'monotonic', side_effect=lambda: clock), redirect_stdout(StringIO()) as output:
            self.assertEqual(subject.gate_up(approve_resources=True), success)
        self.assertEqual(waits, expected_waits)
        retry = f'{operation}: AWS does not allow it yet. A new permission can need a minute. Next try in 2 s.'
        self.assertEqual(output.getvalue().count(retry), len(waits))
        launches = self.gpu_probe_launches(commands)
        self.assertEqual(sum(launch['InstanceType'] == 'g4dn.2xlarge' for launch in launches), len(waits) + 1)

    def test_gate_setup_gives_retry_advice_for_a_timeout(self) -> None:
        _ = self.failed_gpu_probe_output('list-objects-v2', 'TimeoutExpired', advice='Run approved setup again.')

    def test_gate_setup_gives_retry_advice_for_throttling(self) -> None:
        _ = self.failed_gpu_probe_output('list-objects-v2', 'ThrottlingException', advice='Run approved setup again.')

    def test_gate_setup_gives_retry_advice_for_cost_explorer_throttling(self) -> None:
        _ = self.failed_gpu_probe_output('get-cost-and-usage', 'LimitExceededException', advice='Run approved setup again.')

    def test_gate_setup_gives_retry_advice_for_a_server_error(self) -> None:
        _ = self.failed_gpu_probe_output('list-objects-v2', '503', advice='Run approved setup again.')

    def test_gate_setup_reports_one_failure_per_probe_and_one_advice_per_kind(self) -> None:
        subject, _commands = self.gate_fixture(probe_faults={'get-cost-and-usage': 'AccessDenied',
            'list-objects-v2': '503', 'get-object inputs': 'AccessDenied'}, cpu_images=True)
        with redirect_stdout(StringIO()) as output:
            self.assertFalse(subject.gate_up(approve_resources=True))
        lines = output.getvalue().splitlines()
        self.assertEqual([line for line in lines if line.startswith('gate-setup probe:') and ': fail (' in line], [
            'gate-setup probe: get-cost-and-usage: fail (AccessDenied)',
            'gate-setup probe: list-objects-v2: fail (503)',
            'gate-setup probe: get-object inputs: fail (AccessDenied)',
        ])
        self.assertEqual([line for line in lines if line.startswith('gate-setup:')], [
            'gate-setup: Check the gate scaler permissions and repeat approved setup.',
            'gate-setup: Run approved setup again.',
        ])

    def test_gate_setup_rejects_a_scaler_profile_for_another_principal(self) -> None:
        subject, commands = self.gate_fixture(has_gpu_target=False, scaler_arn='fixture-other-principal', cpu_images=True)
        argv = ['deploy.py', 'up', '--workload', 'gates', '--approve-resources',
                '--settings', str(self.settings), '--directory', str(self.state)]
        with (mock.patch.object(deploy, 'Deployment', return_value=subject), mock.patch.object(sys, 'argv', argv),
              redirect_stdout(StringIO()) as output):
            self.assertEqual(deploy.main(), 1)
        lines = output.getvalue().splitlines()
        self.assertEqual([line for line in lines if line.startswith(('gate-setup probe:', 'gate-setup:'))], [
            'gate-setup probe: get-caller-identity: fail. The scaler profile does not match the stack user.',
        ])
        self.assertNotIn('fixture-other-principal', output.getvalue())
        self.assertFalse(any('simulate-principal-policy' in args for args in commands))
        recorded = gate_probe.read_record(self.state)
        assert isinstance(recorded, gate_probe.GateProbeRecord)
        self.assertEqual(recorded.checks, (
            gate_probe.ProbeCheck(gate_probe.AccountCheck(gate_probe.AccountCheckName.CALLER_IDENTITY),
                                  gate_probe.ProbeVerdict.FAIL, gate_probe.ProbeReason.SCALER_IDENTITY_MISMATCH),
        ))

    def test_gate_setup_reports_simulator_access_denial_once_across_regions(self) -> None:
        subject, commands = self.gate_fixture(has_gpu_target=False, probe_faults={'simulate-principal-policy': 'AccessDenied'}, cpu_images=True)
        self.configure_gate(
            'regions=us-east-2 us-west-2\nspot_candidate_regions=us-east-2 us-west-2')
        network = deploy.RegionalNetwork('us-west-2', 'fixture-vpc', [], 'ami-fixture')
        stack = {'region': 'us-west-2', 'subnets': [{'id': 'fixture-other-subnet', 'zone': 'us-west-2a'}]}
        with (mock.patch.object(subject, 'regional_network', return_value=network),
              mock.patch.object(subject, 'regional_gate_stack', return_value=stack), redirect_stdout(StringIO()) as output):
            self.assertTrue(subject.gate_up(approve_resources=True))
        self.assertFalse(any('terminate-instances' in args for args in commands))
        self.assertEqual(sum('simulate-principal-policy' in args for args in commands), 2)
        self.assertEqual([line for line in output.getvalue().splitlines()
                          if line.startswith('gate-setup probe: termination ') or 'SimulatePrincipalPolicy' in line], [
            'gate-setup probe: termination us-east-2 unverified.',
            'gate-setup probe: termination us-west-2 unverified.',
            'gate-setup: The administrator cannot call iam:SimulatePrincipalPolicy.',
        ])

    def test_gate_setup_simulates_the_scaler_termination_grant_without_a_box(self) -> None:
        self.check_gpu_termination_simulation('allowed', success=True)

    def test_gate_setup_fails_on_a_simulated_termination_denial(self) -> None:
        self.check_gpu_termination_simulation('implicitDeny', success=False)

    def test_gate_setup_accepts_a_resource_specific_termination_allow(self) -> None:
        self.check_gpu_termination_simulation('allowed', success=True, resource_specific=True)

    def test_gate_setup_fails_on_a_resource_specific_termination_denial(self) -> None:
        self.check_gpu_termination_simulation('explicitDeny', success=False, resource_specific=True)

    def check_gpu_termination_simulation(self, decision: str, *, success: bool, resource_specific: bool = False) -> None:
        subject, commands = self.gate_fixture(has_gpu_target=False, termination_decision=decision,
                                              resource_specific_simulation=resource_specific, cpu_images=True)
        with redirect_stdout(StringIO()) as output:
            self.assertEqual(subject.gate_up(approve_resources=True), success)
        self.assertEqual(sum('simulate-principal-policy' in args for args in commands), 1)
        self.assertFalse(any('terminate-instances' in args for args in commands))
        report = ('termination us-east-2: pass (permission test, no box ended)' if success
                  else 'termination us-east-2: fail (TerminationGrantDenied)')
        self.assertIn('gate-setup probe: ' + report, output.getvalue())

    def test_gate_setup_simulates_each_saved_spot_candidate_and_fails_on_a_regional_denial(self) -> None:
        subject, commands = self.gate_fixture(denied_region='us-west-2', cpu_images=True)
        self.configure_gate(
            'regions=us-east-2 us-west-2 eu-west-1 eu-west-2\n'
            + 'spot_candidate_regions=us-east-2 us-west-2 eu-west-2 us-east-1')

        def network(_api: aws_target.AwsCli, _settings: aws_config.DeploymentSettings, region: str) -> deploy.RegionalNetwork:
            return deploy.RegionalNetwork(region, 'fixture-vpc', [], 'ami-fixture')

        def stack(_api: aws_target.AwsCli, _settings: aws_config.DeploymentSettings, _outputs: dict[str, str],
                  _parameters: dict[str, str], given: deploy.RegionalNetwork,
                  _digests: deploy.RegionalStackDigests) -> dict[str, object]:
            subnets = [] if given.region == 'eu-west-2' else [{'id': 'fixture-other-subnet', 'zone': given.region + 'a'}]
            return {'region': given.region, 'subnets': subnets}

        with (mock.patch.object(subject, 'regional_network', side_effect=network),
              mock.patch.object(subject, 'regional_gate_stack', side_effect=stack), redirect_stdout(StringIO()) as output):
            self.assertFalse(subject.gate_up(approve_resources=True))
        identity = next(i for i, args in enumerate(commands) if args[6] == 'get-caller-identity' and args[2] != 'build-admin')
        simulations = [(i, args[args.index('--resource-arns') + 1].split(':')[3])
                       for i, args in enumerate(commands) if 'simulate-principal-policy' in args]
        self.assertEqual([region for _, region in simulations], ['us-east-2', 'us-west-2'])
        self.assertTrue(all(i > identity for i, _ in simulations))
        self.assertIn('terminate-instances: pass (test request, no box ended)', output.getvalue())
        self.assertIn('termination us-east-2: pass (permission test, no box ended)', output.getvalue())
        self.assertIn('termination us-west-2: fail (TerminationGrantDenied)', output.getvalue())

    def test_gpu_trial_command_requires_approval_and_checks_credentials(self) -> None:
        subject = deploy.Deployment(self.settings, self.state, self.root / 'output')
        folder = self.root / 'trial-alias'
        folder.symlink_to(self.root, target_is_directory=True)
        with mock.patch.object(gpu_size_trial, 'start_service', return_value=0) as service:
            with self.assertRaisesRegex(deploy.DeploymentRefused, '--approve-resources'):
                _ = subject.gpu_size_trial(self.root / 'trial')
            service.assert_not_called()
            with mock.patch.object(subject, '_check_credentials') as credentials:
                self.assertTrue(subject.gpu_size_trial(folder, approve_resources=True))
            credentials.assert_called_once_with()
        service.assert_called_once()
        assert service.call_args is not None
        self.assertEqual(service.call_args.args[0], folder)

    def test_gpu_trial_service_supplies_the_user_runtime_directory(self) -> None:
        folder = self.root / 'trial'
        folder.mkdir()
        manifest = gpu_size_trial.ValidatedTrialManifest(
            {'trial': folder.name},
            gpu_size_trial.ValidatedManifestIdentity(folder.name, '', (0, 0, 0, 0, 0), folder))
        execute = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
        subject = deploy.Deployment(self.settings, self.state, self.bundle, execute=execute)
        with (mock.patch.dict(os.environ),
              mock.patch.object(aws_config, 'gpu_trial_root', return_value=self.root),
              mock.patch.object(gpu_size_trial, 'validate_prepared', return_value=manifest)):
            _ = os.environ.pop('XDG_RUNTIME_DIR', None)
            self.assertTrue(subject.gpu_size_trial(folder, approve_resources=True))
        assert execute.call_args is not None
        environment = cast(dict[str, str], execute.call_args.kwargs.get('env', {}))
        self.assertEqual(environment.get('XDG_RUNTIME_DIR'), f'/run/user/{os.getuid()}')
        command = cast(list[str], execute.call_args.args[0])
        self.assertEqual(command[:2], ['systemd-run', '--user'])
        self.assertIn('--unit=' + gpu_size_trial.gpu_service_name(folder.name), command)
        execute.assert_called_once_with(command, capture_output=False, text=True, timeout=mock.ANY,
                                        check=False, env=mock.ANY)

    def test_gpu_trial_cli_routes_the_approved_run(self) -> None:
        folder = self.root / 'trial'
        argv = ['deploy.py', 'gpu-size-trial', 'run', '--trial-folder', str(folder),
                '--settings', str(self.settings), '--directory', str(self.state), '--approve-resources']
        with (mock.patch.object(sys, 'argv', argv),
              mock.patch.object(deploy.Deployment, 'gpu_size_trial', return_value=True) as run):
            self.assertEqual(deploy.main(), 0)
        run.assert_called_once_with(folder, approve_resources=True)

    def test_gpu_trial_permission_preserves_normal_gate_scope(self) -> None:
        source = ledger.mapping(cast(object, json.loads(deploy.TEMPLATE.read_text())))
        resources = ledger.mapping(source['Resources'])
        properties = [ledger.mapping(ledger.mapping(resources[name])['Properties'])
                      for name in ('GateScalerPolicy', 'GateGpuTrialScalerPolicy')]
        statements = tuple(row for policy in properties for row in ledger.rows(ledger.mapping(policy['PolicyDocument']), 'Statement')
                           if 'Fn::If' not in row)
        scopes = [ledger.mapping(ledger.mapping(row['Condition'])['StringEquals'])
                  for row in statements if row.get('Condition')
                  and 'ec2:InstanceType' in ledger.mapping(ledger.mapping(row['Condition']).get('StringEquals', {}))]
        self.assertEqual([row['ec2:InstanceType'] for row in scopes],
                         [{'Ref': 'GateInstanceTypes'}, {'Ref': 'GateGpuInstanceTypes'}])
        for row in scopes:
            self.assertEqual(row['aws:RequestTag/Workload'], 'cloud-claude-gate')
            self.assertEqual(row['ec2:InstanceMarketType'], 'spot')
        regional = ledger.mapping(deploy.region_gate_template()['Resources'])
        self.assertNotIn('GateScalerPolicy', regional)
        self.assertNotIn('GateGpuTrialScalerPolicy', regional)
        self.assertNotIn('GateImageReadScalerPolicy', regional)
        gpu_statements = ledger.rows(ledger.mapping(properties[1]['PolicyDocument']), 'Statement')
        vcpu_grants: list[tuple[object, object]] = []
        for row in gpu_statements:
            action = row['Action']
            actions = (action,) if isinstance(action, str) else gpu_trial_records.string_list(action)
            if 'ec2:DescribeInstanceTypes' in actions:
                vcpu_grants.append((row['Effect'], row['Resource']))
        self.assertEqual(vcpu_grants, [('Allow', '*')])
        gpu_instance = gpu_statements[0]
        self.assertEqual(ledger.mapping(ledger.mapping(gpu_instance['Condition'])['Null'])['aws:RequestTag/GpuSizeTrial'], 'false')
        self.assertIn('ec2:InstanceProfile', ledger.mapping(ledger.mapping(gpu_instance['Condition'])['ArnEquals']))
        granted = [statement for statement in gpu_statements if 's3:ResourceAccount' in
                   ledger.mapping(ledger.mapping(statement.get('Condition', {})).get('StringEquals', {}))]
        bucket_scope, object_scope = granted
        self.assertIn('s3:ListBucket', cast(list[str], bucket_scope['Action']))
        self.assertCountEqual(cast(list[str], object_scope['Action']),
                              ('s3:GetObject', 's3:PutObject', 's3:AbortMultipartUpload'))
        text_setting(self.root / 'cloud_gate.conf', 'spot_candidate_regions', 'us-east-1 eu-central-1 ap-south-1')
        gates = conf.read(self.root / 'cloud_gate.conf')
        settings = aws_config.read_deployment_settings(self.settings)
        deployment = 'd' * 32
        prefix = f'arn:aws:s3:::cloud-claude-gate-{deployment}-'
        parameters = deploy.gate_parameters(settings, gates, 'aws', '123456789012', deployment, [], [])
        refs: dict[str, object] = {'GateGpuBucketArns': parameters['GateGpuBucketArns'].split(','),
                                  'GateGpuInputArns': parameters['GateGpuInputArns'].split(','),
                                  'GateGpuCreationArn': parameters['GateGpuCreationArn']}
        for statement, suffix in ((bucket_scope, ''), (object_scope, '/requests/gpu-size-trial/*')):
            self.assertEqual(ledger.mapping(ledger.mapping(statement['Condition'])['StringEquals'])['s3:ResourceAccount'],
                             {'Ref': 'AWS::AccountId'})
            arns = plan_run.resolve_template(statement['Resource'], refs, {})
            self.assertCountEqual(cast(list[str], arns),
                                  [prefix + region + suffix for region in ('us-east-1', 'eu-central-1')])
        object_arns = cast(list[str], plan_run.resolve_template(object_scope['Resource'], refs, {}))
        for region, key, allowed in (
            ('eu-central-1', 'requests/gpu-size-trial/closure/key', True),
            ('eu-central-1', 'nested/requests/gpu-size-trial/closure/key', False),
            ('ap-south-1', 'requests/gpu-size-trial/closure/key', False),
        ):
            with self.subTest(region=region, key=key):
                self.assertEqual(any(fnmatchcase(prefix + region + '/' + key, arn) for arn in object_arns), allowed)
        create, = (statement for statement in gpu_statements
                   if statement['Effect'] == 'Allow' and 's3:CreateBucket' in cast(list[str], statement['Action']))
        self.assertEqual(create['Resource'], bucket_scope['Resource'])
        deny_name, = (statement for statement in gpu_statements if 'NotResource' in statement)
        deny_location, = (statement for statement in gpu_statements
                          if statement['Effect'] == 'Deny' and 'Resource' in statement)
        self.assertEqual((deny_name['Effect'], deny_name['Action']), ('Deny', 's3:CreateBucket'))
        self.assertEqual(deny_location['Action'], 's3:CreateBucket')
        self.assertEqual(deny_location['Resource'], deny_name['NotResource'])
        self.assertEqual(ledger.mapping(deny_location['Condition']),
                         {'StringNotEquals': {'aws:RequestedRegion': 'us-east-1'}, 'Null': {'s3:LocationConstraint': 'true'}})
        self.assertEqual(ledger.mapping(ledger.mapping(create['Condition'])['StringEqualsIfExists']),
                         {'s3:LocationConstraint': '${aws:RequestedRegion}'})
        bucket_arns = cast(list[str], plan_run.resolve_template(create['Resource'], refs, {}))
        enforced_arn = plan_run.resolve_template(deny_name['NotResource'], refs, {})
        assert isinstance(enforced_arn, str)
        for name_region, endpoint, allowed in (('eu-central-1', 'eu-central-1', True),
                                                ('us-east-1', 'us-east-1', True),
                                                ('eu-central-1', 'us-east-1', False),
                                                ('ap-south-1', 'ap-south-1', False)):
            with self.subTest(name_region=name_region, endpoint=endpoint):
                requested = prefix + name_region
                self.assertEqual(requested in bucket_arns
                    and requested == enforced_arn.replace('${aws:RequestedRegion}', endpoint), allowed)

    def test_gate_deployment_rejects_a_change_to_a_rust_resource(self) -> None:
        subject, commands = self.gate_fixture('Instance')
        with self.assertRaisesRegex(deploy.DeploymentRefused, 'Rust resource'):
            _ = subject.gate_up(approve_resources=True)
        self.assertFalse(any('execute-change-set' in args for args in commands))
        self.assertTrue(any('delete-change-set' in args for args in commands))
        self.assertFalse((self.state / 'gate-deployment.json').exists())


    def test_update_refuses_replacement_for_each_protected_resource_type(self) -> None:
        subject = self.update_fixture()
        for logical, kind in (
                ('Instance', 'AWS::EC2::Instance'), ('DataVolume', 'AWS::EC2::Volume'),
                ('DataAttachment', 'AWS::EC2::VolumeAttachment'), ('Interface', 'AWS::EC2::NetworkInterface'),
                ('InterfaceAttachment', 'AWS::EC2::NetworkInterfaceAttachment'), ('Address', 'AWS::EC2::EIP'),
                ('Association', 'AWS::EC2::EIPAssociation'), ('Budget', 'AWS::Budgets::Budget')):
            for replacement in ('True', 'Conditional'):
                with self.subTest(kind=kind, replacement=replacement):
                    _ = (self.root / 'update-plan.json').write_text(json.dumps({'Changes': [{'ResourceChange': {
                        'LogicalResourceId': logical, 'ResourceType': kind, 'Replacement': replacement}}]}))
                    before = len(self.commands('execute-change-set'))
                    with self.assertRaisesRegex(deploy.DeploymentRefused, logical) as failure:
                        _ = subject.apply(approve_resources=True)
                    self.assertIn(kind, str(failure.exception))
                    self.assertIn('deploy.py down --approve-destroy, then deploy.py up --approve-resources', str(failure.exception))
                    self.assertEqual(len(self.commands('execute-change-set')), before)
                    self.assertFalse((self.root / 'update-change-set.json').exists())

    def test_account_update_supplies_the_new_image_read_parameter_for_deployed_gates(self) -> None:
        subject = self.update_fixture()
        (self.state / 'gate-deployment.json').touch()
        text_setting(self.root / 'cloud_gate.conf', 'spot_candidate_regions', 'us-east-2 eu-west-1')
        _ = subject.apply(approve_resources=True)
        arguments = cast(list[str], self.commands('create-change-set')[-1]['args'])
        values = cast(object, json.loads(arguments[arguments.index('--parameters') + 1]))
        parameters = {row['ParameterKey']: row for row in ledger.rows({'rows': values}, 'rows')}
        self.assertEqual(parameters['EnableGates'], {'ParameterKey': 'EnableGates', 'UsePreviousValue': True})
        self.assertEqual(parameters['GateImageReadRegions'], {
            'ParameterKey': 'GateImageReadRegions', 'ParameterValue': 'us-east-2,eu-west-1'})

    def test_update_refuses_removal_for_each_protected_type(self) -> None:
        subject = self.update_fixture()
        for kind in ('AWS::EC2::Instance', 'AWS::EC2::Volume', 'AWS::EC2::VolumeAttachment',
                     'AWS::EC2::NetworkInterface', 'AWS::EC2::NetworkInterfaceAttachment',
                     'AWS::EC2::EIP', 'AWS::EC2::EIPAssociation', 'AWS::Budgets::Budget'):
            with self.subTest(kind=kind):
                _ = (self.root / 'update-plan.json').write_text(json.dumps({'Changes': [{'ResourceChange': {
                    'LogicalResourceId': 'OldResource', 'ResourceType': kind, 'Action': 'Remove'}},
                    {'ResourceChange': {'LogicalResourceId': 'NewResource', 'ResourceType': kind, 'Action': 'Add'}}]}))
                before = len(self.commands('execute-change-set'))
                with self.assertRaisesRegex(deploy.DeploymentRefused, 'OldResource') as failure:
                    _ = subject.apply(approve_resources=True)
                self.assertIn(kind, str(failure.exception))
                self.assertIn('deploy.py down --approve-destroy, then deploy.py up --approve-resources', str(failure.exception))
                self.assertEqual(len(self.commands('execute-change-set')), before)
                self.assertFalse((self.root / 'update-change-set.json').exists())

    def test_unexecuted_update_cleanup_preserves_each_refusal_and_reports_delete_failure(self) -> None:
        subject = self.update_fixture()
        for cause in ('spending check refused', 'preparation check refused', 'create wait failed', 'protected removal'):
            for delete_fails in (False, True):
                with self.subTest(cause=cause, delete_fails=delete_fails):
                    if cause == 'protected removal':
                        _ = (self.root / 'update-plan.json').write_text(json.dumps({'Changes': [{'ResourceChange': {
                            'LogicalResourceId': 'Protected', 'ResourceType': 'AWS::EC2::Instance', 'Action': 'Remove'}}]}))
                    if cause == 'create wait failed':
                        (self.root / 'fail-wait-change-set-create-complete').touch()
                    if delete_fails:
                        (self.root / 'fail-down-delete-change-set').touch()
                    settings = aws_config.read_deployment_settings(self.settings)
                    prepared = subject.prepare()
                    before = len(self.commands('execute-change-set'))
                    with mock.patch.object(subject, '_before_request', side_effect=deploy.DeploymentRefused(cause)):
                        with self.assertRaises((deploy.DeploymentRefused, aws_target.AwsUnavailable)) as failure:
                            subject._update_stack(settings, prepared.parameters)  # pyright: ignore[reportPrivateUsage]
                    expected = {'create wait failed': 'fixture wait failed', 'protected removal': 'Protected'}.get(cause, cause)
                    self.assertIn(expected, str(failure.exception))
                    args = cast(list[str], self.commands('create-change-set')[-1]['args'])
                    name = args[args.index('--change-set-name') + 1]
                    self.assertEqual('unexecuted change set remains: ' + name in str(failure.exception), delete_fails)
                    self.assertEqual((self.root / 'update-change-set.json').exists(), delete_fails)
                    self.assertEqual(len(self.commands('execute-change-set')), before)
                    for filename in ('update-change-set.json', 'update-plan.json', 'fail-down-delete-change-set',
                                     'fail-wait-change-set-create-complete'):
                        (self.root / filename).unlink(missing_ok=True)

    def test_lost_update_creation_response_discards_the_recovered_change_set(self) -> None:
        subject = self.update_fixture()
        execute = subject.execute
        before = len(self.commands('execute-change-set'))
        def lose_response(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                          check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            result = execute(arguments, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)
            if 'create-change-set' in arguments:
                return subprocess.CompletedProcess(arguments, 1, '', 'update creation response lost')
            return result
        subject.execute = lose_response
        with self.assertRaisesRegex(aws_target.AwsUnavailable, 'update creation response lost'):
            _ = subject.apply(approve_resources=True)
        self.assertTrue(self.commands('describe-change-set'))
        self.assertTrue(self.commands('delete-change-set'))
        self.assertFalse((self.root / 'update-change-set.json').exists())
        self.assertEqual(len(self.commands('execute-change-set')), before)

    def test_cleanup_value_and_os_errors_preserve_the_original_refusal(self) -> None:
        subject = self.update_fixture()
        settings = aws_config.read_deployment_settings(self.settings)
        prepared = subject.prepare()
        api = subject._api(settings)  # pyright: ignore[reportPrivateUsage]
        call = api.call
        for error in (ValueError('cleanup value error'), OSError('cleanup OS error')):
            with self.subTest(error=type(error).__name__):
                def fail_delete(operation: str, *arguments: str, service: str = 'ec2',
                                timeout_s: float | None = None) -> dict[str, object]:
                    if operation == 'delete-change-set':
                        raise error
                    return call(operation, *arguments, service=service, timeout_s=timeout_s)
                with (mock.patch.object(subject, '_api', return_value=api),
                      mock.patch.object(api, 'call', side_effect=fail_delete),
                      mock.patch.object(subject, '_before_request', side_effect=deploy.DeploymentRefused('original spending refusal'))):
                    with self.assertRaisesRegex(deploy.DeploymentRefused, 'original spending refusal') as failure:
                        subject._update_stack(settings, prepared.parameters)  # pyright: ignore[reportPrivateUsage]
                args = cast(list[str], self.commands('create-change-set')[-1]['args'])
                name = args[args.index('--change-set-name') + 1]
                self.assertIn('unexecuted change set remains: ' + name, str(failure.exception))
                self.assertNotIn(str(error), str(failure.exception))
                self.assertTrue((self.root / 'update-change-set.json').exists())
                (self.root / 'update-change-set.json').unlink()


    def test_foundation_preparation_refusal_discards_the_reservation(self) -> None:
        subject = self.deployment()
        _ = subject.prepare()
        confirm = subject._confirm_preparation  # pyright: ignore[reportPrivateUsage]
        def refuse(settings: aws_config.DeploymentSettings, parameters: dict[str, str], *, renew: bool = False) -> None:
            if renew:
                raise deploy.DeploymentRefused('foundation preparation changed')
            confirm(settings, parameters, renew=renew)
        with mock.patch.object(subject, '_confirm_preparation', side_effect=refuse):
            with self.assertRaisesRegex(deploy.DeploymentRefused, 'foundation preparation changed'):
                _ = subject.apply(approve_resources=True)
        self.assertFalse((self.root / 'change-set.json').exists())
        self.assertFalse(self.commands('deploy'))

    def test_failure_redacts_the_prepared_address_after_the_private_file_changes(self) -> None:
        subject = self.update_fixture()
        notification = self.notification_file.read_text().strip()
        execute = subject.execute
        for remove in (False, True):
            with self.subTest(remove=remove):
                def fail(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                         check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
                    if 'execute-change-set' in arguments:
                        if remove:
                            self.notification_file.unlink()
                        else:
                            _ = self.notification_file.write_text('changed@example.invalid\n')
                        return subprocess.CompletedProcess(arguments, 1, '', 'update refused ' + notification)
                    return execute(arguments, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)
                subject.execute = fail
                try:
                    with self.assertRaisesRegex(aws_target.AwsUnavailable, 'update refused <notification address>') as failure:
                        _ = subject.apply(approve_resources=True)
                    self.assertNotIn(notification, str(failure.exception))
                    self.assertIn('stack status: UPDATE_COMPLETE', str(failure.exception))
                finally:
                    _ = self.notification_file.write_text(notification + '\n')
                    subject.execute = execute

    def test_create_reservation_failures_report_events_reason_status_and_redact(self) -> None:
        subject = self.deployment()
        prepared = subject.prepare()
        notification = prepared.parameters['NotificationEmail']
        execute = subject.execute
        for operation in ('create-change-set', 'wait'):
            with self.subTest(operation=operation):
                failed = False
                def fail(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                         check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
                    nonlocal failed
                    if failed and 'describe-stacks' in arguments:
                        return subprocess.CompletedProcess(arguments, 0, json.dumps({'Stacks': [{'StackStatus': 'CREATE_FAILED'}]}), '')
                    if operation == 'create-change-set' and operation in arguments:
                        failed = True
                        return subprocess.CompletedProcess(arguments, 1, '',
                            'reservation refused ' + notification + ' AWS_SESSION_TOKEN=fixture-token')
                    result = execute(arguments, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)
                    if 'describe-change-set' in arguments and result.returncode == 0:
                        reply = ledger.mapping(cast(object, json.loads(result.stdout)))
                        reply['StatusReason'] = 'reservation reason ' + notification
                        return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')
                    if operation == 'wait' and 'wait' in arguments:
                        failed = True
                        return subprocess.CompletedProcess(arguments, 1, '',
                            'reservation refused ' + notification + ' AWS_SESSION_TOKEN=fixture-token')
                    return result
                _ = (self.root / 'describe-stack-events.json').write_text(json.dumps({'StackEvents': [{
                    'Timestamp': datetime.fromtimestamp(self.now, UTC).isoformat(), 'LogicalResourceId': 'Foundation',
                    'ResourceType': 'AWS::CloudFormation::Stack', 'ResourceStatus': 'CREATE_FAILED',
                    'ResourceStatusReason': 'event reason ' + notification}]}))
                subject.execute = fail
                try:
                    with self.assertRaises(aws_target.AwsUnavailable) as failure:
                        _ = subject.apply(approve_resources=True)
                    reason = subject.admin.redact(str(failure.exception))
                    self.assertIn('reservation refused <notification address>', reason)
                    self.assertIn('AWS_SESSION_TOKEN=[redacted]', reason)
                    self.assertNotIn('fixture-token', reason)
                    self.assertIn('Foundation (AWS::CloudFormation::Stack): CREATE_FAILED: event reason <notification address>', reason)
                    self.assertIn('stack status: CREATE_FAILED', reason)
                    self.assertNotIn(notification, reason)
                    if operation == 'wait':
                        self.assertIn('reservation reason <notification address>', reason)
                        self.assertFalse((self.root / 'change-set.json').exists())
                    events = cast(list[str], self.commands('describe-stack-events')[-1]['args'])
                    expected = 'fixture-build' if operation == 'create-change-set' else ledger.text(
                        aws_config.deployment_record(self.state), 'stack_id')
                    self.assertEqual(events[events.index('--stack-name') + 1], expected)
                finally:
                    subject.execute = execute


    def test_foundation_apply_never_requests_builder_compute(self) -> None:
        subject = self.update_fixture()
        outputs = subject.apply(approve_resources=True)
        self.assertNotIn('ComputeEnabled', outputs)
        self.assertNotIn('InstanceId', outputs)
        self.assertTrue(outputs['BudgetName'])
        self.assertFalse(self.commands('start-instances'))
        self.assertFalse(self.commands('run-instances'))
        self.assertFalse(ledger.CostLedger(self.state).pending_compute_requests())
        self.assertTrue(ledger.CostLedger(self.state).read_snapshot().inventories[-1].builder_removed)

    def test_empty_update_is_success_without_execution_or_compute_request(self) -> None:
        subject = self.update_fixture()
        _ = (self.root / 'update-plan.json').write_text(json.dumps({
            'Status': 'FAILED', 'StatusReason': "The submitted information didn't contain changes."}))
        (self.root / 'fail-wait-change-set-create-complete').touch()
        before = len(self.commands('execute-change-set'))
        outputs = subject.apply(approve_resources=True)
        self.assertNotIn('ComputeEnabled', outputs)
        self.assertEqual(len(self.commands('execute-change-set')), before)
        self.assertFalse(ledger.CostLedger(self.state).pending_compute_requests())
        self.assertTrue(self.commands('delete-change-set'))


    def test_change_set_creation_and_execution_failures_report_the_cause(self) -> None:
        subject = self.update_fixture()
        notification = self.notification_file.read_text().strip()
        for operation in ('create-change-set', 'execute-change-set'):
            with self.subTest(operation=operation):
                execute = subject.execute
                def fail(arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float,
                         check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
                    result = execute(arguments, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)
                    if operation in arguments:
                        return subprocess.CompletedProcess(arguments, 1, '', 'operation refused ' + notification)
                    return result
                _ = (self.root / 'update-plan.json').write_text(json.dumps({'StatusReason': 'change set refused ' + notification}))
                subject.execute = fail
                try:
                    with self.assertRaises(aws_target.AwsUnavailable) as failure:
                        _ = subject.apply(approve_resources=True)
                    reason = str(failure.exception)
                    self.assertIn('operation refused <notification address>', reason)
                    self.assertIn('change set refused <notification address>', reason)
                    self.assertIn('stack status: UPDATE_COMPLETE', reason)
                    self.assertNotIn(notification, reason)
                finally:
                    subject.execute = execute
                # Reconcile any execution request before the next case.
                _ = subject.prepare()


    def test_saved_image_is_empty_when_its_image_is_gone(self) -> None:
        subject = self.deployment()
        _ = (self.state / 'image.json').write_text(json.dumps({'image_id': 'ami-cache', 'system': SYSTEM}))
        with mock.patch.object(aws_target.AwsCli, 'call', side_effect=aws_target.AwsUnavailable('InvalidAMIID.NotFound')):
            self.assertEqual(box.saved_image(subject._api(aws_config.read_deployment_settings(self.settings)), self.state), {})  # pyright: ignore[reportPrivateUsage]

    def test_create_saved_image_tags_the_image_and_snapshot(self) -> None:
        subject = self.deployment()
        api = subject._api(aws_config.read_deployment_settings(self.settings))  # pyright: ignore[reportPrivateUsage]
        image = box.create_saved_image(api, self.state, 'i-fixture', name='fixture-image',
            tags=[{'Key': box.IMAGE_OWNER_TAG, 'Value': 'true'}], identity={}, exclude_devices=('/dev/sdf',))
        self.assertEqual(image, {'image_id': 'ami-cache'})
        self.assertEqual(box.saved_image(api, self.state)['ImageId'], 'ami-cache')


    def test_down_keeps_its_journal_after_a_gate_image_refusal_and_can_retry(self) -> None:
        _ = self.removal_fixture()
        folder = self.state / 'gate-image'
        saved = self.root / 'gate-image-data'
        saved.mkdir()
        _ = (saved / 'image.json').write_text('fixture image data')
        folder.symlink_to(saved, target_is_directory=True)
        success, output = self.down_output()
        self.assertFalse(success, output)
        self.assertEqual(self.commands('deregister-image'), [])
        self.assertIn('gate-image: refused:', output)
        self.assertTrue(folder.is_symlink())
        self.assertEqual((saved / 'image.json').read_text(), 'fixture image data')
        self.assertTrue((self.state / 'down.json').is_file())
        self.assertFalse((self.state / 'down-complete.json').exists())
        self.assertTrue((self.state / 'deployment.json').is_file())
        folder.unlink()
        _ = saved.rename(folder)
        success, output = self.down_output(frozenset(('legacy-gate',)))
        self.assertTrue(success, output)
        self.assertFalse(folder.exists())
        self.assertFalse((self.state / 'down.json').exists())
        self.assertTrue((self.state / 'down-complete.json').is_file())

    def test_down_keeps_and_reports_the_saved_image(self) -> None:
        _ = self.removal_fixture()
        path = self.state / 'image.json'
        _ = path.write_text(json.dumps({'image_id': 'ami-cache', 'system': SYSTEM, 'idle_stop_system': SYSTEM}))
        before = path.read_bytes()
        gate_directory = self.state / 'gate-image'
        gate_directory.mkdir()
        _ = (gate_directory / 'image.json').write_text('{"image_id":"ami-gate"}')
        regional = self.state / 'regional-images.json'
        saved = {'cpu': {'region': 'us-east-2', 'image': 'ami-cpu', 'name': 'cpu-image', 'snapshots': ['snap-cpu']}}
        write_text_atomic(regional, json.dumps(saved))
        success, output = self.down_output()
        self.assertTrue(success, output)
        self.assertIn('down: image kept: builder-cache in us-east-1. The next up can use it.', output)
        self.assertNotIn('ami-cache', output)
        self.assertIn('kept: legacy-gate in us-east-1: not in the image removal list', output)
        self.assertIn('kept: cpu-image in us-east-2: not in the image removal list', output)
        self.assertEqual(remote.read_record(regional), saved)
        self.assertEqual(self.commands('deregister-image'), [])
        self.assertEqual(self.commands('delete-snapshot'), [])
        self.assertTrue(gate_directory.exists())
        success, output = self.down_output(frozenset(('cpu-image',)))
        self.assertTrue(success, output)
        deregister, = self.commands('deregister-image')
        delete, = self.commands('delete-snapshot')
        deregister_arguments = cast(list[str], deregister['args'])
        delete_arguments = cast(list[str], delete['args'])
        self.assertEqual(deregister_arguments[deregister_arguments.index('--image-id') + 1], 'ami-cpu')
        self.assertEqual(delete_arguments[delete_arguments.index('--snapshot-id') + 1], 'snap-cpu')
        self.assertTrue(gate_directory.exists())
        self.assertEqual(path.read_bytes(), before)


    def prepare_running_costs(self) -> tuple[int, ledger.CostLedger]:
        start = int(datetime(2026, 1, 15, tzinfo=UTC).timestamp())
        self.replace('daily_limit_usd', '20')
        self.costs({'fallback_usd_per_hour': '0.10', 'fixed_usd_per_month': '300',
                    'price_max_age_seconds': '86400', 'observation_max_age_seconds': '86400',
                    'cost_explorer_read_usd': '0'})
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(start, (ledger.PricedResource('storage', Decimal('300')),),
                                                        'retained storage'))
        book.record_price(ledger.PriceSample(start, Decimal('0.483'), 'fresh Spot price'))
        book.observe(ledger.InstanceObservation(start, 'running', 'confirmed running instance'))
        self.set_clock(start + 23 * 3600)
        return start, book

    def test_unconfirmed_request_adds_costs_without_reversing_a_limit_refusal(self) -> None:
        start, book = self.prepare_running_costs()
        before = book.guard(self.settings, 'deployment', self.now, notify=lambda _event: True)
        self.assertIsInstance(before, ledger.SpendingRefused)
        self.assertIsInstance(before.evidence.costs, ledger.CostEstimate)
        if not isinstance(before.evidence.costs, ledger.CostEstimate):
            self.fail('the guard must price the running instance')
        book.record_compute_request(ledger.ComputeRequest(start, 'fixture-build', 'us-east-1', Decimal('0.5')))
        after = book.guard(self.settings, 'deployment', self.now, notify=lambda _event: True)
        self.assertIsInstance(after, ledger.SpendingRefused)
        self.assertIsInstance(after.evidence.costs, ledger.CostEstimate)
        if not isinstance(after.evidence.costs, ledger.CostEstimate):
            self.fail('the guard must price the running instance and request')
        request_usd = Decimal('0.5') * Decimal(23)
        self.assertGreaterEqual(after.evidence.costs.daily.usd, before.evidence.costs.daily.usd + request_usd)
        self.assertGreaterEqual(after.evidence.costs.monthly.usd, before.evidence.costs.monthly.usd + request_usd)
        self.assertEqual([r for r in after.evidence.costs.intervals if r.source != 'unconfirmed compute request'],
                         list(before.evidence.costs.intervals))

    def test_unconfirmed_request_keeps_confirmed_running_uptime(self) -> None:
        start, book = self.prepare_running_costs()
        before = self.instance_intervals(self.now)
        book.record_compute_request(ledger.ComputeRequest(start, 'fixture-build', 'us-east-1', Decimal('0.5')))
        after = self.instance_intervals(self.now)
        self.assertEqual(sum(r[3] for r in before), 23 * 3600)
        self.assertEqual(sum(r[3] for r in after), sum(r[3] for r in before))
        self.assertEqual(after, [*before, (start, self.now, Decimal('11.5'), 0)])


    def removal_fixture(self, *, save_node: bool = True) -> dict[str, object]:
        _ = self.update_fixture()
        state = remote.read_record(self.root / 'fake-stack.json')
        outputs = ledger.mapping(state['outputs'])
        outputs.update(InstanceId='i-fixture', DataVolumeId='vol-created', ComputeEnabled='true')
        state['instance_state'] = 'stopped'
        write_text_atomic(self.root / 'fake-stack.json', json.dumps(state))
        saved = deployment_record = remote.read_record(self.state / 'deployment.json')
        saved.update(outputs={**outputs, 'DataVolumeId': ''}, data_volume_id='vol-created')
        write_text_atomic(self.state / 'deployment.json', json.dumps(saved))
        _ = (self.root / 'volume-owner').write_text(str(deployment_record['deployment_id']))
        write_text_atomic(self.state / 'up.json', json.dumps({'box-join': {}} if save_node else {}))
        (self.state / 'up').mkdir(exist_ok=True)
        (self.state / 'up/controller.lock').touch()
        ledger.CostLedger(self.state).observe(ledger.InstanceObservation(self.now, 'terminated', 'historical builder fixture'), confirms_transition=True)
        self.fake_commands(f'#!{sys.executable}\n' + r'''import json, os, pathlib, sys
root = pathlib.Path(os.environ['DEPLOY_FIXTURE'])
p = root / 'controller-enabled'
args = sys.argv[1:]
with (root / 'systemctl-commands').open('a') as log: log.write(' '.join(args) + '\n')
if 'disable' in args:
    if (root / 'fail-service').exists(): sys.exit(1)
    p.unlink(missing_ok=True)
elif 'enable' in args: p.touch()
elif 'is-enabled' in args: print('enabled' if p.exists() else 'disabled')
elif 'is-active' in args: print('active' if p.exists() else 'inactive')
else: raise AssertionError(args)
''', 'systemctl')
        (self.root / 'controller-enabled').touch()
        devices: dict[str, object] = {'devices': [{'id': 'device-box', 'hostname': 'aws-build', 'tags': ['tag:build-aws']},
                                                {'id': 'device-other', 'hostname': 'other', 'tags': []}]}
        if save_node:
            saved = remote.read_record(self.state / 'deployment.json')
            saved.update(tailscale_node_id='device-box', tailscale_instance_id='i-fixture')
            _ = (self.state / 'deployment.json').write_text(json.dumps(saved))
        policy = FakeTailnet()
        def tailnet(method: str, endpoint: str, body: bytes, headers: dict[str, str], timeout: float) -> box.PolicyReply:
            self.assertGreater(timeout, 0)
            self.assertIn('Content-Type' if endpoint == 'oauth/token' else 'Authorization', headers)
            self.assertTrue(body if method == 'POST' else not body)
            if (self.root / 'fail-tailnet').exists():
                raise box.BoxRefused('fixture device removal failure')
            if endpoint == 'oauth/token':
                return box.PolicyReply({'access_token': 'fixture-token'})
            if method == 'GET' and endpoint == 'tailnet/-/devices':
                return box.PolicyReply(devices)
            if method == 'DELETE' and endpoint.startswith('device/'):
                device_id = endpoint.removeprefix('device/')
                self.assertTrue(any(row['id'] == device_id for row in ledger.rows(devices, 'devices')))
                devices['devices'] = [row for row in ledger.rows(devices, 'devices') if row['id'] != device_id]
                return box.PolicyReply({})
            if '/acl' in endpoint or '/keys' in endpoint:
                return policy(method, endpoint, body, headers, timeout)
            raise AssertionError((method, endpoint))
        _ = cast(object, self.enterContext(mock.patch.object(box, 'tailnet_request', side_effect=tailnet)))
        _ = cast(object, self.enterContext(mock.patch.object(target_config, 'ssh_target_state_directory', return_value=self.state)))
        return devices


    def down_output(self, image_removal: frozenset[str] | None = None) -> tuple[bool, str]:
        output = StringIO()
        with redirect_stdout(output):
            subject = self.deployment()
            subject.image_removal = teardown.ImageRemovalList(image_removal)
            success = subject.down(approve_destroy=True)
        return success, output.getvalue()


    def test_down_never_joined_box_reports_no_device_without_deleting_one(self) -> None:
        devices = self.removal_fixture(save_node=False)
        devices['devices'] = [row for row in ledger.rows(devices, 'devices') if row['id'] == 'device-other']
        stages = remote.read_record(self.state / 'up.json')
        self.assertNotIn('box-join', stages)
        self.assertNotIn('tailscale_node_id', remote.read_record(self.state / 'deployment.json'))
        with mock.patch.object(box.Tailnet, 'delete_device') as delete:
            success, output = self.down_output()
        self.assertTrue(success, output)
        self.assertIn('tailscale-device: no device', output)
        delete.assert_not_called()
        self.assertEqual([row['id'] for row in ledger.rows(devices, 'devices')], ['device-other'])
        self.assertFalse((self.state / 'deployment.json').exists())

    def test_down_removes_rebuilt_foundation_without_a_data_volume(self) -> None:
        _ = self.removal_fixture()
        success, output = self.down_output()
        self.assertTrue(success, output)
        subject = self.deployment()
        _ = subject.prepare()
        outputs = subject.apply(approve_resources=True)
        self.assertNotIn('ComputeEnabled', outputs)
        self.assertNotIn('InstanceId', outputs)
        self.assertNotIn('DataVolumeId', outputs)
        saved = remote.read_record(self.state / 'deployment.json')
        self.assertFalse(saved.get('data_volume_id'))
        before = len(self.commands())
        success, output = self.down_output()
        self.assertTrue(success, output)
        operations = [cast(list[str], row['args'])[5] for row in self.commands()[before:]]
        self.assertIn('delete-stack', operations)
        self.assertIn('delete-budget', operations)
        self.assertNotIn('describe-volumes', operations)
        self.assertNotIn('delete-volume', operations)
        self.assertNotIn('update-stack', operations)
        self.assertFalse((self.root / 'fake-stack.json').exists())
        self.assertFalse((self.state / 'deployment.json').exists())
        self.assertTrue((self.state / 'down-complete.json').exists())

    def test_down_second_node_identity_check_refuses_without_a_journal(self) -> None:
        devices = self.removal_fixture(save_node=False)
        with mock.patch.object(box.Tailnet, 'call', side_effect=[box.PolicyReply({'devices': []}),
                                                               box.PolicyReply(devices)]) as check, \
             mock.patch.object(box.Tailnet, 'delete_device') as delete:
            success, output = self.down_output()
        self.assertFalse(success, output)
        self.assertIn('tailscale-device: refused: missing saved Tailscale node id; run deploy.py up', output)
        self.assertEqual(check.call_args_list, [mock.call('GET', 'devices'), mock.call('GET', 'devices')])
        delete.assert_not_called()
        self.assertFalse((self.state / 'down.json').exists())
        self.assertTrue((self.state / 'deployment.json').exists())
        self.assertEqual([row['id'] for row in ledger.rows(devices, 'devices')], ['device-box', 'device-other'])

    def test_down_checks_each_required_saved_identity_before_changes(self) -> None:
        _ = self.removal_fixture()
        path = self.state / 'deployment.json'
        original = path.read_text()
        fields = ('data_volume_id', 'budget_name', 'deployment_id', 'tailscale_instance_id',
                  'scaler_user', 'name', 'arn', 'user_id')
        for field in fields:
            with self.subTest(field=field):
                saved = ledger.mapping(cast(object, json.loads(original)))
                parent = ledger.mapping(saved['scaler_user']) if field in ('name', 'arn', 'user_id') else saved
                del parent[field]
                _ = path.write_text(json.dumps(saved))
                before = {file: file.read_bytes() for file in self.state.rglob('*') if file.is_file()}
                success, output = self.down_output()
                self.assertFalse(success, output)
                self.assertIn('identity: refused:', output)
                self.assertIn('run deploy.py up once to record it', output)
                self.assertEqual({file: file.read_bytes() for file in self.state.rglob('*') if file.is_file()}, before)
                self.assertFalse((self.state / 'down.json').exists())
                self.assertFalse((self.root / 'systemctl-commands').exists())
        _ = path.write_text(original)

    def test_down_dry_run_changes_nothing_and_needs_no_credentials(self) -> None:
        before = {path: path.read_bytes() for path in self.root.rglob('*') if path.is_file()}
        with mock.patch.dict(os.environ, {'AWS_SHARED_CREDENTIALS_FILE': ''}), redirect_stdout(StringIO()) as output:
            self.assertTrue(self.deployment().down())
        self.assertIn('/home build cache is lost', output.getvalue())
        self.assertIn('delete the contents of the home gate bucket', output.getvalue())
        self.assertIn('gate-deployment.json', output.getvalue())
        self.assertIn('admin.gpg, and the box image', output.getvalue())
        self.assertIn('--approve-destroy', output.getvalue())
        self.assertEqual({path: path.read_bytes() for path in self.root.rglob('*') if path.is_file()}, before)

    def test_down_removes_only_the_deployments_lazy_gpu_buckets(self) -> None:
        _ = self.removal_fixture()
        identity = remote.read_record(self.state / 'deployment.json')
        deployment = ledger.text(identity, 'deployment_id')
        prefix = 'cloud-claude-gate-' + deployment
        region = 'eu-central-1'
        bucket = prefix + '-' + region
        unrelated = [prefix, 'cloud-claude-gate-another-us-west-2']
        operations = ('abort-multipart-upload', 'delete-objects', 'delete-bucket')
        for refused in ([], [prefix + '-eu-south-1', prefix + '-us-west-2']):
            with self.subTest(refused=refused):
                before = {operation: len(self.commands(operation)) for operation in operations}
                for file, contents in (
                    ('list-buckets', {'Buckets': [{'Name': name} for name in [*refused, bucket, *unrelated]]}),
                    ('get-bucket-tagging', {'TagSet': [{'Key': 'GateDeployment', 'Value': deployment},
                                                      {'Key': 'Workload', 'Value': 'cloud-claude-gate'}]}),
                    ('list-multipart-uploads', {'Uploads': [
                        {'Key': 'requests/gpu-size-trial/incomplete', 'UploadId': 'one'}]}),
                    ('list-objects-v2', {'Contents': [{'Key': 'requests/gpu-size-trial/closure/export'}]}),
                    ('abort-multipart-upload', {}),
                ):
                    write_text_atomic(self.root / (file + '.json'), json.dumps(contents))
                for name in refused:
                    write_text_atomic(self.root / f'get-bucket-tagging-{name}.json', '{"TagSet":[]}')

                success, output = self.down_output()

                self.assertEqual(success, not refused, output)
                self.assertIn(f'removed: regional GPU bucket {bucket}', output)
                for name in refused:
                    self.assertIn(f'{name}: The bucket has incorrect ownership tags', output)
                for operation in operations:
                    command, = self.commands(operation)[before[operation]:]
                    args = cast(list[str], command['args'])
                    self.assertEqual(args[args.index('--bucket') + 1], bucket)
                    self.assertEqual(args[args.index('--expected-bucket-owner') + 1], identity['account_id'])
                    self.assertEqual(args[args.index('--region') + 1], region)
                remaining = ledger.rows(remote.read_record(self.root / 'list-buckets.json'), 'Buckets')
                self.assertEqual([row['Name'] for row in remaining], [*refused, *unrelated])

    def test_down_removes_resources_and_preserves_spend_and_other_profiles(self) -> None:
        devices = self.removal_fixture()
        _ = write_config_fixture(self.root / 'build_targets.conf', 'targets=mac,natedev\n')
        self.assertEqual([target.name for target in target_config.read_targets()], ['mac', 'natedev'])
        original = self.settings.read_bytes()
        before = ledger.CostLedger(self.state).read_snapshot()
        with self.credentials.open('a') as handle:
            _ = handle.write('\n[unrelated]\naws_access_key_id=other-id\naws_secret_access_key=other-value\n')
        (self.root / 'admin.gpg').touch()
        charges = self.state / 'charges/day.json'
        charges.parent.mkdir(exist_ok=True)
        _ = charges.write_text('retained charge evidence')
        with mock.patch.object(box, 'close_routing', wraps=box.close_routing) as close:
            success, output = self.down_output()
        close.assert_called_once_with(self.settings)
        self.assertTrue(success, output)
        self.assertIn('data volume; the /home build cache is lost', output)
        self.assertNotIn('down: image kept:', output)
        self.assertIn('retained Budget', output)
        self.assertEqual([row['hostname'] for row in ledger.rows(devices, 'devices')], ['other'])
        self.assertEqual(admin_secrets.read_profiles(self.credentials).sections(), ['unrelated'])
        self.assertEqual(self.credentials.stat().st_mode & 0o777, 0o600)
        self.assertEqual(charges.read_text(), 'retained charge evidence')
        self.assertEqual(self.settings.read_bytes(), original)
        self.assertFalse(remote.read_record(self.state / 'routing.json')['enabled'])
        after = ledger.CostLedger(self.state).read_snapshot()
        self.assertEqual(after.reconciliations, before.reconciliations)
        self.assertEqual(after.events, before.events)
        self.assertEqual(after.prices, before.prices)
        self.assertEqual(after.observations[-1].state, 'terminated')
        self.assertFalse((self.state / 'deployment.json').exists())
        self.assertFalse((self.state / 'up.json').exists())
        self.assertTrue((self.root / 'admin.gpg').exists())
        operations = [cast(list[str], row['args'])[5] for row in self.commands()]
        self.assertNotIn('update-stack', operations)
        self.assertLess(operations.index('delete-stack'), operations.index('delete-volume'))
        before_commands = len(self.commands())
        before_service = (self.root / 'systemctl-commands').read_text()
        success, output = self.down_output()
        self.assertTrue(success, output)
        self.assertTrue(all(line.endswith(': present') for line in self.previous_output(output, 'down').splitlines()), output)
        later = [cast(list[str], row['args'])[5] for row in self.commands()[before_commands:]]
        self.assertFalse(any(operation.startswith(('delete-', 'update-')) for operation in later))
        self.assertNotIn('disable', (self.root / 'systemctl-commands').read_text()[len(before_service):])
        self.assertNotIn('fixture-admin-secret', output)
        self.assertNotIn('fixture-secret-only-in-credentials', output)

    def test_down_resumes_after_each_removal_failure(self) -> None:
        devices = self.removal_fixture()
        self.assertIn('devices', devices)
        failures = (('fail-service', 'routing-off'), ('fail-tailnet', 'tailscale-device'),
                    ('fail-down-delete-access-key', 'scaler-keys'),
                    ('fail-down-delete-stack', 'foundation'), ('fail-down-delete-volume', 'retained-resources'),
                    ('fail-down-delete-budget', 'retained-resources'))
        for filename, stage in failures:
            with self.subTest(stage=stage, command=filename):
                (self.root / filename).touch()
                success, output = self.down_output()
                self.assertFalse(success, output)
                self.assertIn(stage + ': refused:', output)
                self.assertTrue((self.state / 'deployment.json').exists())
                self.assertFalse(remote.read_record(self.state / 'routing.json')['enabled'])
                (self.root / filename).unlink()
        success, output = self.down_output()
        self.assertTrue(success, output)
        self.assertEqual(len(self.commands('update-stack')), 0)
        self.assertEqual(len(self.commands('delete-stack')), 1)
        self.assertEqual(len(self.commands('delete-volume')), 1)

    def test_down_resumes_when_cloudformation_already_deleted_the_scaler(self) -> None:
        _ = self.removal_fixture()
        interrupted = self.root / 'fail-down-delete-stack'
        interrupted.touch()
        success, output = self.down_output()
        self.assertFalse(success, output)
        self.assertIn('foundation: refused:', output)
        self.assertTrue((self.state / 'down.json').is_file())
        interrupted.unlink()

        stack_path = self.root / 'fake-stack.json'
        stack = remote.read_record(stack_path)
        stack['status'] = 'DELETE_FAILED'
        saved = remote.read_record(self.state / 'deployment.json')
        bucket = 'cloud-claude-gate-' + ledger.text(saved, 'deployment_id')
        ledger.mapping(stack['outputs'])['GateBucket'] = bucket
        write_text_atomic(stack_path, json.dumps(stack))
        (self.root / 'deleted-scaler').touch()
        success, output = self.down_output()
        self.assertFalse(success, output)
        self.assertIn('scaler-keys: refused: NoSuchEntity', output)
        self.assertEqual(self.commands('delete-stack'), [])

        write_text_atomic(self.root / 'describe-stack-resource.json', json.dumps({'StackResourceDetail': {
            'PhysicalResourceId': 'build-scaler', 'ResourceStatus': 'DELETE_COMPLETE',
        }}))
        write_text_atomic(self.root / 'get-bucket-tagging.json',
                          json.dumps({'TagSet': [{'Key': 'GateDeployment', 'Value': saved['deployment_id']}]}))
        write_text_atomic(self.root / 'list-objects-v2.json', '{}')
        before = len(self.commands('list-access-keys'))

        success, output = self.down_output()

        self.assertTrue(success, output)
        self.assertEqual(len(self.commands('list-access-keys')), before)
        self.assertEqual(len(self.commands('delete-stack')), 1)
        args = cast(list[str], self.commands('list-objects-v2')[-1]['args'])
        self.assertEqual(args[args.index('--bucket') + 1], bucket)
        self.assertFalse((self.state / 'down.json').exists())

    def test_down_refuses_a_live_claim_after_disabling_routing(self) -> None:
        devices = self.removal_fixture()
        self.assertIn('devices', devices)
        before = len(self.commands())
        claim = write_aws_claim(self.state, kept=False)
        success, output = self.down_output()
        self.assertFalse(success)
        self.assertIn('AWS claims remain live', output)
        self.assertFalse(remote.read_record(self.state / 'routing.json')['enabled'])
        self.assertFalse((self.root / 'controller-enabled').exists())
        self.assertEqual([cast(list[str], row['args'])[5] for row in self.commands()[before:]],
                         ['get-caller-identity', 'describe-stacks'])
        self.assertTrue(claim.exists())
        claim.unlink()
        success, output = self.down_output()
        self.assertTrue(success, output)

    def test_down_preserves_a_kept_claim_and_completes(self) -> None:
        _ = self.removal_fixture()
        path = write_aws_claim(self.state, kept=True)
        original = path.read_bytes()
        with mock.patch.object(box, 'running_claims', wraps=box.running_claims) as claims:
            success, output = self.down_output()
        self.assertTrue(success, output)
        self.assertEqual(claims.call_count, 2)
        self.assertEqual(path.read_bytes(), original)

    def test_down_ignores_a_reservation_and_preserves_its_file(self) -> None:
        _ = self.removal_fixture()
        path = write_aws_claim(self.state, kept=False, remote=False)
        original = path.read_bytes()
        with mock.patch.object(box, 'running_claims', wraps=box.running_claims) as claims:
            success, output = self.down_output()
        self.assertTrue(success, output)
        self.assertEqual(claims.call_count, 2)
        self.assertEqual(path.read_bytes(), original)

    def test_down_refuses_a_running_claim_before_device_removal(self) -> None:
        devices = self.removal_fixture()
        read_claims = box.running_claims
        calls = 0
        def claims(paths: mac_test.StatePaths) -> tuple[mac_test.HeldClaim, ...]:
            nonlocal calls
            calls += 1
            if calls == 2:
                _ = write_aws_claim(self.state, kept=False)
            return read_claims(paths)
        with mock.patch.object(box, 'running_claims', side_effect=claims):
            success, output = self.down_output()
        self.assertFalse(success, output)
        self.assertIn('tailscale-device: refused: AWS claims remain live', output)
        self.assertEqual(calls, 2)
        self.assertEqual(len(ledger.rows(devices, 'devices')), 2)
        self.assertTrue((self.state / 'claims/job.json').exists())


    def test_down_verifies_immutable_account_region_and_stack_before_any_change(self) -> None:
        devices = self.removal_fixture()
        self.assertIn('devices', devices)
        path = self.state / 'deployment.json'
        original = path.read_bytes()
        saved = remote.read_record(path)
        for field, value in (('account_id', '999999999999'), ('region', 'us-west-2'),
                             ('stack_id', 'arn:aws:cloudformation:us-east-1:123456789012:stack/fixture-build/other')):
            with self.subTest(field=field):
                _ = path.write_text(json.dumps({**saved, field: value}))
                files = {p: p.read_bytes() for p in self.state.rglob('*') if p.is_file()}
                before = len(self.commands())
                success, output = self.down_output()
                self.assertFalse(success, output)
                self.assertIn('identity: refused:', output)
                self.assertEqual({p: p.read_bytes() for p in self.state.rglob('*') if p.is_file()}, files)
                self.assertTrue((self.root / 'controller-enabled').exists())
                self.assertFalse(any(cast(list[str], r['args'])[5].startswith(('delete-', 'update-')) for r in self.commands()[before:]))
        path.unlink()
        success, output = self.down_output()
        self.assertFalse(success, output)
        self.assertIn('saved deployment identity', output)
        _ = path.write_bytes(original)
        success, output = self.down_output()
        self.assertTrue(success, output)
        mutations = [cast(list[str], r['args']) for r in self.commands() if cast(list[str], r['args'])[5] in ('update-stack', 'delete-stack')]
        self.assertTrue(mutations)
        self.assertTrue(all(args[args.index('--stack-name') + 1] == saved['stack_id'] for args in mutations))

    def test_down_deletes_only_the_saved_node_and_refuses_missing_node_identity(self) -> None:
        devices = self.removal_fixture()
        path = self.state / 'deployment.json'
        saved = remote.read_record(path)
        del saved['tailscale_node_id']
        _ = path.write_text(json.dumps(saved))
        success, output = self.down_output()
        self.assertFalse(success, output)
        self.assertIn('run deploy.py up once to record it', output)
        self.assertEqual([row['id'] for row in ledger.rows(devices, 'devices')], ['device-box', 'device-other'])
        devices['devices'] = [*ledger.rows(devices, 'devices'), {'id': 'other-box', 'hostname': 'aws-build', 'tags': ['tag:build-aws']}]
        ledger.rows(devices, 'devices')[0]['nodeId'] = 'node-confirmed'
        saved.update(tailscale_node_id='node-confirmed', tailscale_instance_id='i-fixture')
        _ = path.write_text(json.dumps(saved))
        success, output = self.down_output()
        self.assertTrue(success, output)
        self.assertEqual([row['id'] for row in ledger.rows(devices, 'devices')], ['device-other', 'other-box'])

    def test_down_refuses_a_replaced_scaler_user_before_deleting_keys(self) -> None:
        devices = self.removal_fixture()
        self.assertIn('devices', devices)
        self.replace('scaler_user_name', 'another-user')
        override = self.root / 'get-user.json'
        _ = override.write_text(json.dumps({'User': {'Arn': 'arn:aws:iam::123456789012:user/build-scaler', 'UserId': 'recreated-user'}}))
        before = len(self.commands('delete-access-key'))
        success, output = self.down_output()
        self.assertFalse(success, output)
        self.assertIn('scaler ARN or UserId differs', output)
        self.assertEqual(len(self.commands('delete-access-key')), before)
        override.unlink()
        success, output = self.down_output()
        self.assertTrue(success, output)
        args = cast(list[str], self.commands('delete-access-key')[-1]['args'])
        self.assertEqual(args[args.index('--user-name') + 1], 'build-scaler')

    def test_down_refuses_stale_journals_and_foreign_retained_volume_tags(self) -> None:
        devices = self.removal_fixture()
        self.assertIn('devices', devices)
        saved = remote.read_record(self.state / 'deployment.json')
        journal = self.state / 'down.json'
        _ = journal.write_text(json.dumps({**saved, 'deployment_id': '0' * 32}))
        success, output = self.down_output()
        self.assertFalse(success, output)
        self.assertIn('removal journal differs', output)
        self.assertTrue((self.root / 'controller-enabled').exists())
        journal.unlink()
        override = self.root / 'describe-volumes.json'
        _ = override.write_text(json.dumps({'Volumes': [{'VolumeId': 'vol-created', 'State': 'available', 'Attachments': [],
                                                         'Tags': [{'Key': 'DeploymentId', 'Value': 'another-deployment'},
                                                                  {'Key': 'aws:cloudformation:stack-id', 'Value': saved['stack_id']}]}]}))
        success, output = self.down_output()
        self.assertFalse(success, output)
        self.assertIn('deployment ownership tag', output)
        self.assertEqual(self.commands('delete-volume'), [])
        override.unlink()
        success, output = self.down_output()
        self.assertTrue(success, output)
        args = cast(list[str], self.commands('delete-budget')[-1]['args'])
        self.assertEqual(args[args.index('--budget-name') + 1], 'fixture-build-monthly-' + str(saved['deployment_id']))


    def test_review_in_progress_stack_has_no_resources_to_reconcile(self) -> None:
        _ = (self.root / 'review-stack').write_text('empty change set')
        _ = self.update_fixture()
        state = remote.read_record(self.root / 'fake-stack.json')
        outputs = ledger.mapping(state['outputs'])
        outputs.update(InstanceId='i-fixture', DataVolumeId='vol-created', ComputeEnabled='true')
        state['instance_state'] = 'stopped'
        write_text_atomic(self.root / 'fake-stack.json', json.dumps(state))
        saved = deployment_record = remote.read_record(self.state / 'deployment.json')
        saved.update(outputs={**outputs, 'DataVolumeId': ''}, data_volume_id='vol-created')
        write_text_atomic(self.state / 'deployment.json', json.dumps(saved))
        _ = (self.root / 'volume-owner').write_text(str(deployment_record['deployment_id']))
        write_text_atomic(self.state / 'up.json', json.dumps({'box-join': {}}))
        ledger.CostLedger(self.state).observe(ledger.InstanceObservation(self.now, 'terminated', 'historical builder fixture'), confirms_transition=True)
        self.assertEqual(len(self.commands('deploy')), 2)


    def test_prepare_refuses_missing_or_unreadable_notification_files(self) -> None:
        self.notification_file.unlink()
        for unreadable in (False, True):
            with self.subTest(unreadable=unreadable):
                if unreadable:
                    self.notification_file.mkdir()
                with self.assertRaises((deploy.DeploymentRefused, ValueError)) as failure:
                    _ = self.deployment().prepare()
                self.assertIn('notification_email_file', str(failure.exception))
                self.assertIn(str(self.notification_file), str(failure.exception))

    def test_prepare_refuses_invalid_notification_content_without_printing_it(self) -> None:
        for content in ('', ' \n', 'build example@example.invalid', 'build.example.invalid',
                        'build@example.invalid\nother@example.invalid\n'):
            with self.subTest(content=content):
                _ = self.notification_file.write_text(content)
                with self.assertRaises((deploy.DeploymentRefused, ValueError)) as failure:
                    _ = self.deployment().prepare()
                message = str(failure.exception)
                self.assertIn('notification_email_file', message)
                self.assertIn(str(self.notification_file), message)
                if content.strip():
                    self.assertNotIn(content.strip(), message)

    def test_prepare_refuses_notification_paths_inside_the_public_repository(self) -> None:
        tracked_path = Path(__file__).resolve()
        self.notification_file.unlink()
        self.notification_file.symlink_to(tracked_path)
        for path in (tracked_path, self.notification_file):
            with self.subTest(path=path):
                self.replace('notification_email_file', str(path))
                with self.assertRaises((deploy.DeploymentRefused, ValueError)) as failure:
                    _ = self.deployment().prepare()
                self.assertIn('notification_email_file', str(failure.exception))
                self.assertIn(str(path.resolve()), str(failure.exception))

    def test_prepare_uses_the_private_notification_address_in_saved_parameters(self) -> None:
        self.replace('notification_email_file', '~/notification-email')
        _ = self.notification_file.write_text('  build@example.invalid\n')
        prepared = self.deployment().prepare()
        self.assertEqual(prepared.parameters['NotificationEmail'], 'build@example.invalid')
        saved = cast(list[dict[str, str]], json.loads((self.bundle / 'parameters.json').read_text()))
        self.assertEqual([row['ParameterValue'] for row in saved if row['ParameterKey'] == 'NotificationEmail'],
                         ['build@example.invalid'])
        _ = self.notification_file.write_text('other@example.invalid\n')
        updated = self.deployment().prepare()
        self.assertEqual(updated.parameters['NotificationEmail'], 'other@example.invalid')
        self.assertNotEqual(updated.fingerprint, prepared.fingerprint)

    def test_apply_refuses_when_the_private_notification_file_disappears_after_prepare(self) -> None:
        subject = self.deployment()
        _ = subject.prepare()
        self.notification_file.unlink()
        with self.assertRaises((deploy.DeploymentRefused, ValueError)) as failure:
            _ = subject.apply(approve_resources=True)
        self.assertIn('notification_email_file', str(failure.exception))
        self.assertIn(str(self.notification_file), str(failure.exception))
        self.assertEqual(self.commands('deploy'), [])


    def test_a_live_limit_change_after_preparation_refuses_every_resource(self) -> None:
        subject = self.deployment()
        _ = subject.prepare()
        self.set_clock(self.now + 60)
        ledger.CostLedger(self.state).record_inventory(
            ledger.ResourceInventory(self.now, (ledger.PricedResource('volume', Decimal(300)),), 'fixture'))
        self.replace('daily_limit_usd', '1')
        with self.assertRaisesRegex(deploy.DeploymentRefused, 'daily_limit'):
            _ = subject.apply(approve_resources=True)
        self.assertEqual(self.commands(), [])

    def test_a_limit_change_during_the_foundation_deploy_refuses_the_next_change(self) -> None:
        subject = self.deployment()
        _ = subject.prepare()
        execute = subject.execute

        def change_limit(arguments: Sequence[str], *, capture_output: bool, text: bool,
                         timeout: float, check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            result = execute(arguments, capture_output=capture_output, text=text, timeout=timeout, check=check, env=env)
            if 'deploy' in arguments:
                self.replace('monthly_limit_usd', '1')
            return result

        subject.execute = change_limit
        with self.assertRaises(deploy.DeploymentRefused):
            _ = subject.apply(approve_resources=True)
        calls = self.commands('deploy')
        self.assertEqual(len(calls), 1)

    def test_apply_requires_explicit_user_gate_and_private_credentials(self) -> None:
        subject = self.deployment()
        _ = subject.prepare()
        with self.assertRaises(deploy.DeploymentRefused):
            _ = subject.apply()
        self.credentials.chmod(0o644)
        with self.assertRaises(deploy.DeploymentRefused):
            _ = subject.apply(approve_resources=True)
        self.assertEqual(self.commands(), [])


    def test_prepare_preserves_existing_cost_and_claim_evidence(self) -> None:
        subject = self.deployment()
        _ = subject.prepare()
        book = ledger.CostLedger(self.state)
        book.observe(ledger.InstanceObservation(self.now, 'stopped', 'fixture'))
        self.set_clock(self.now + 1)
        _ = subject.prepare()
        self.assertEqual(book.read_snapshot().observations, [ledger.InstanceObservation(self.now - 1, 'stopped', 'fixture')])


    def test_template_enforces_budget_retention_and_one_time_gate_boxes(self) -> None:
        template = remote.read_record(deploy.TEMPLATE)
        resources = cast(dict[str, dict[str, object]], template['Resources'])
        for name in ('InstanceRole', 'InstanceProfile', 'SecurityGroup', 'LaunchTemplate', 'Instance', 'DataVolume',
                     'DataAttachment', 'ScalerPolicy', 'StopRole', 'BudgetStop', 'StopPolicy'):
            with self.subTest(retired_builder_resource=name):
                self.assertNotIn(name, resources)
        budget_resource = resources['MonthlyBudget']
        self.assertEqual(budget_resource['DeletionPolicy'], 'Retain')
        self.assertEqual(budget_resource['UpdateReplacePolicy'], 'Retain')
        budget = cast(dict[str, object], budget_resource['Properties'])
        budget_data = cast(dict[str, object], budget['Budget'])
        self.assertEqual(budget_data['BudgetLimit'], {'Amount': {'Ref': 'MonthlyLimitUsd'}, 'Unit': 'USD'})
        launch = cast(dict[str, object], resources['GateLaunchTemplate']['Properties'])
        data = cast(dict[str, object], launch['LaunchTemplateData'])
        self.assertEqual(data['InstanceMarketOptions'], {
            'MarketType': 'spot', 'SpotOptions': {'SpotInstanceType': 'one-time',
            'InstanceInterruptionBehavior': 'terminate', 'MaxPrice': {'Ref': 'GateSpotMaxPrice'}}})
        self.assertEqual(data['InstanceInitiatedShutdownBehavior'], 'terminate')
        mappings = cast(list[dict[str, object]], data['BlockDeviceMappings'])
        self.assertIs(cast(dict[str, object], mappings[0]['Ebs'])['DeleteOnTermination'], True)
        self.assertEqual(cast(dict[str, object], data['MetadataOptions'])['HttpTokens'], 'required')
        self.assertNotIn('AccessKey', json.dumps(template))
        self.assertNotIn('mkfs', json.dumps(template))


    def refuse_command(self, arguments: Sequence[str], *, capture_output: bool, text: bool,
                       timeout: float, check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        self.assertIsNone(env)
        _ = (capture_output, text, timeout, check)
        raise AssertionError(f'disabled tick called AWS: {arguments}')


    def test_compute_update_revalidates_the_selected_image(self) -> None:
        subject = self.deployment()
        _ = subject.prepare()
        _ = subject.apply(approve_resources=True)
        self.replace('ami_id', 'ami-unverified')
        _ = subject.prepare()
        with self.assertRaisesRegex(deploy.DeploymentRefused, 'image identity'):
            _ = subject.apply(approve_resources=True)
        self.assertEqual(len(self.commands('describe-images')), 2)
        self.assertEqual(len(self.commands('deploy')), 2)


    def fake_commands(self, source: str, *names: str) -> None:
        for name in names:
            path = self.root / 'bin' / name
            _ = path.write_text(source)
            path.chmod(0o700)

    def run_bash(self, path: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(['bash', str(path)], capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)

    def patch_source(self, path: str) -> str:
        if not self.patch_sections:
            patch = (deploy.TEMPLATE.parent / 'nixos.patch').read_text()
            for section in patch.split('diff --git ')[1:]:
                name = section.splitlines()[0].split(' b/', 1)[1]
                self.patch_sections[name] = '\n'.join(line[1:] for line in section.splitlines()
                                                     if line.startswith('+') and not line.startswith('+++')) + '\n'
        return self.patch_sections[path]

    def install_reviewed_template(self) -> None:
        hosts = self.root / 'nixos/hosts'
        _ = (hosts / 'aws-build-base.nix').write_text(self.patch_source('hosts/aws-build-base.nix'))

    def reviewed_bundle(self) -> str:
        self.install_reviewed_template()
        with mock.patch.object(sys, 'argv', ['deploy.py', 'bootstrap', '--settings', str(self.settings),
                                           '--output', str(self.bundle)]):
            self.assertEqual(deploy.main(), 0)
        return (self.bundle / 'bootstrap.sh').read_text()


    def install_volume_fakes(self) -> None:
        state = self.root / 'volume-state'
        state.mkdir()
        _ = (state / 'data-volume-id').write_text('vol-0123456789abcdef0\n')
        (self.root / 'device').touch()
        fake = r'''#!/bin/sh
set -eu
root=$DEPLOY_FIXTURE
case ${0##*/} in
  udevadm) test "$1" = wait ;;
  readlink)
    test "$1" = -f
    test "$2" = /dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_vol0123456789abcdef0
    printf '%s/device\n' "$root" ;;
  lsblk)
    case "$3" in
      SERIAL) printf '%s\n' "$(cat "$root/serial")" ;;
      TYPE) printf 'disk\n' ;;
      *) test "$3" = MOUNTPOINTS ;;
    esac ;;
  blkid)
    test "$1" = -s
    test "$3" = -o
    test "$4" = value
    test "$5" = "$root/device"
    if test -f "$root/TYPE" || test -f "$root/LABEL"; then
      if test -f "$root/$2"; then cat "$root/$2"; else printf '\n'; fi
    else
      printf '\n'
      exit 2
    fi ;;
  wipefs)
    if test -f "$root/TYPE"; then cat "$root/TYPE"; else printf '\n'; fi ;;
  mkfs.ext4)
    test "$#" -eq 3
    test "$1" = -L
    test "$2" = aws-home
    test "$3" = "$root/device"
    printf 'format\n' >> "$root/formats"
    printf 'ext4\n' > "$root/TYPE"
    printf 'aws-home\n' > "$root/LABEL" ;;
  *) exit 1 ;;
esac
'''
        self.fake_commands(fake, 'udevadm', 'readlink', 'lsblk', 'blkid', 'wipefs', 'mkfs.ext4')

    def volume_script(self, *, bootstrap: bool, existing: str = '') -> Path:
        base = self.patch_source('hosts/aws-build-base.nix')
        host = self.patch_source('hosts/aws-build.nix')
        self.assertRegex(host, r'imports\s*=\s*\[\s*\(import\s+\./aws-build-base\.nix\b')
        self.assertIn('existingVolume = if bootstrap then installation.existingVolume else "";', base)
        if bootstrap:
            self.replace('existing_data_volume_id', existing)
            source = self.reviewed_bundle()
            installation = source.split('    installation = {', 1)[1].split('    };', 1)[0]
            volume = re.search(r'existingVolume = ("[^"\n]*");', installation)
            delay = re.search(r'volumeWaitSeconds = ([0-9]+);', installation)
            if volume is None or delay is None:
                self.fail('the rendered installation needs volume settings')
            existing = cast(str, json.loads(volume.group(1)))
            wait = '--timeout=' + delay.group(1)
        else:
            source, existing, wait = base, '', ''
        volume_script = source.split('systemd.services.aws-build-volume = {', 1)[1]
        script = volume_script.split("script = ''\n", 1)[1].split("\n    '';", 1)[0]
        bindings = {
            '${pkgs.systemd}/bin/udevadm': 'udevadm',
            '${lib.optionalString bootstrap "--timeout=${toString installation.volumeWaitSeconds}"}': wait,
            '${if bootstrap then "false" else "true"}': 'false' if bootstrap else 'true',
            '${lib.escapeShellArg existingVolume}': shlex.quote(existing),
            '/var/lib/aws-build': str(self.root / 'volume-state'),
            'test -b "$device"': 'test -f "$device"',
        }
        self.assertEqual(script.count('test -b "$device"'), 1)
        for name, value in bindings.items():
            script = script.replace(name, value)
        self.assertNotIn('${', script)
        path = self.root / ('bootstrap-volume.sh' if bootstrap else 'host-volume.sh')
        _ = path.write_text(script)
        return path


    def test_earlier_day_request_costs_do_not_reduce_the_next_days_reconciled_guard_totals(self) -> None:
        self.text_setting('accounting_zone', 'America/New_York')
        self.costs({'fixed_usd_per_month': '0', 'cost_explorer_read_usd': '0',
                    'observation_max_age_seconds': '259200', 'daily_limit_usd': '18'})
        start = int(datetime(2026, 2, 1, tzinfo=UTC).timestamp())
        end = start + 86400
        self.set_clock(end + 3600)
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(start, (ledger.PricedResource('volume', Decimal(0)),), 'fixture'))
        book.observe(ledger.InstanceObservation(start, 'stopped', 'confirmed stopped'))
        book.reconcile(ledger.CostReconciliation(self.now, start, end, Decimal(24), 'UTC bill'))
        before = book.guard(self.settings, 'deployment', self.now, lambda _event: True)
        before_costs = narrow(self, before.evidence.costs, ledger.CostEstimate)
        self.assertEqual(before_costs.daily.usd, Decimal(19))
        self.assertEqual(before_costs.monthly.usd, Decimal(19))
        self.assertIsInstance(before, ledger.SpendingRefused)
        request = ledger.ComputeRequest(start, 'replacement', 'us-east-1', Decimal(2))
        book.record_compute_request(request)
        book.resolve_compute_request(request, ledger.ComputeResourcesAbsent(start + 5 * 3600))
        after = book.guard(self.settings, 'deployment', self.now, lambda _event: True)
        after_costs = narrow(self, after.evidence.costs, ledger.CostEstimate)
        self.assertGreaterEqual(after_costs.daily.usd, before_costs.daily.usd)
        self.assertGreaterEqual(after_costs.monthly.usd, before_costs.monthly.usd)
        self.assertIsInstance(after, ledger.SpendingRefused)
        self.assertEqual(sum(row.confirmed_uptime_s for row in after_costs.intervals), 0)

    def test_lower_price_keeps_each_established_day_and_the_guard_refusal(self) -> None:
        self.text_setting('accounting_zone', 'America/New_York')
        self.costs({'fixed_usd_per_month': '0', 'cost_explorer_read_usd': '0',
                    'observation_max_age_seconds': '259200', 'price_max_age_seconds': '259200',
                    'fallback_usd_per_hour': '1', 'daily_limit_usd': '20'})
        start = int(datetime(2026, 2, 1, tzinfo=UTC).timestamp())
        end = start + 86400
        self.set_clock(end)
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(start, (ledger.PricedResource('volume', Decimal(0)),), 'fixture'))
        book.observe(ledger.InstanceObservation(start, 'running', 'confirmed running'))
        book.observe(ledger.InstanceObservation(end, 'stopped', 'confirmed stopped'))
        book.record_price(ledger.PriceSample(start, Decimal('0.1'), 'earlier day price'))
        book.record_price(ledger.PriceSample(start + 5 * 3600, Decimal(1), 'later day price'))
        book.reconcile(ledger.CostReconciliation(self.now, start, end, Decimal(24), 'Cost Explorer'))
        before = book.guard(self.settings, 'deployment', self.now, lambda _event: True)
        self.assertIsInstance(before, ledger.SpendingRefused)
        before_costs = narrow(self, before.evidence.costs, ledger.CostEstimate)
        book.record_price(ledger.PriceSample(start + 6 * 3600, Decimal('0.1'), 'lower later price'))
        reopened = ledger.CostLedger(self.state)
        after = reopened.guard(self.settings, 'deployment', self.now, lambda _event: True)
        after_costs = narrow(self, after.evidence.costs, ledger.CostEstimate)
        self.assertGreaterEqual(after_costs.daily.usd, before_costs.daily.usd)
        self.assertGreaterEqual(after_costs.monthly.usd, before_costs.monthly.usd)
        self.assertIsInstance(after, ledger.SpendingRefused)
        saved = reopened.path.read_bytes()
        snapshot = reopened.read_snapshot()
        readonly = ledger.costs_from_evidence(snapshot, aws_config.read_settings(self.settings), self.now)
        self.assertEqual(reopened.path.read_bytes(), saved)
        self.assertEqual(snapshot, reopened.read_snapshot())
        self.assertEqual(readonly.daily, after_costs.daily)

        charges = self.state / 'charges'
        charges.mkdir()
        reading = ledger.ChargeRead('2026-02-01', self.now + 1, start, end, Decimal(24), Decimal(0), Decimal(0))
        _ = (charges / '2026-02-01.json').write_text(json.dumps(ledger.charge_record(reading)))
        recovered = reopened.refresh_charges(self.settings, self.now + 1,
                                             lambda _start, _end: self.fail('recover the saved reply first'))
        self.assertEqual(recovered, reading)
        resolved = reopened.guard(self.settings, 'deployment', self.now + 1, lambda _event: True)
        resolved_costs = narrow(self, resolved.evidence.costs, ledger.CostEstimate)
        self.assertGreaterEqual(resolved_costs.daily.usd, before_costs.daily.usd)
        self.assertGreaterEqual(resolved_costs.monthly.usd, before_costs.monthly.usd)
        self.assertIsInstance(resolved, ledger.SpendingRefused)

    def test_matching_bill_adds_no_reconciliation_charge(self) -> None:
        self.costs({'fixed_usd_per_month': '0', 'cost_explorer_read_usd': '0',
                    'observation_max_age_seconds': '259200', 'price_max_age_seconds': '259200'})
        start = self.now - 86400
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(start, (ledger.PricedResource('volume', Decimal(0)),), 'fixture'))
        book.observe(ledger.InstanceObservation(start, 'running', 'confirmed running'))
        book.record_price(ledger.PriceSample(start, Decimal(1), 'confirmed price'))
        book.reconcile(ledger.CostReconciliation(self.now, start, self.now, Decimal(24), 'UTC bill'))
        costs = book.estimate(aws_config.read_settings(self.settings), self.now)
        self.assertEqual(ledger.period_cost(costs.intervals, start, self.now), Decimal(24))
        self.assertEqual(sum(r.usd for r in costs.intervals if r.kind == 'reconciliation'), Decimal(0))

    def test_readonly_measurements_leave_reconciled_day_totals_unestablished(self) -> None:
        self.costs({'fixed_usd_per_month': '0', 'cost_explorer_read_usd': '0'})
        start = self.now - 3600
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(start, (ledger.PricedResource('volume', Decimal(0)),), 'fixture'))
        book.observe(ledger.InstanceObservation(start, 'stopped', 'confirmed stopped'))
        book.observe(ledger.InstanceObservation(self.now, 'stopped', 'fresh confirmed stopped'))
        book.reconcile(ledger.CostReconciliation(self.now, start, self.now, Decimal(2), 'UTC bill'))
        saved = book.path.read_bytes()
        snapshot = book.read_snapshot()
        costs = ledger.costs_from_evidence(snapshot, aws_config.read_settings(self.settings), self.now)
        self.assertEqual(costs.daily.usd, Decimal(2))
        self.assertEqual(snapshot.reconciliations[0].established_days, ())
        self.assertEqual(book.path.read_bytes(), saved)
        _ = book.estimate(aws_config.read_settings(self.settings), self.now)
        reopened = ledger.CostLedger(self.state).read_snapshot()
        self.assertEqual(reopened.reconciliations[0].established_days,
                         (ledger.EstablishedDayCost(DAY, Decimal(2)),))

    def test_estimate_preserves_distinct_replies_for_the_same_period(self) -> None:
        self.costs({'fixed_usd_per_month': '0', 'cost_explorer_read_usd': '0'})
        start = self.now - 60
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(start, (ledger.PricedResource('volume', Decimal(0)),), 'fixture'))
        book.observe(ledger.InstanceObservation(start, 'stopped', 'confirmed stopped'))
        readings = (ledger.CostReconciliation(self.now, start, self.now, Decimal(2), 'UTC bill'),
                    ledger.CostReconciliation(self.now, start, self.now, Decimal(1), 'UTC bill'))
        for reading in readings:
            book.reconcile(reading)
        costs = book.estimate(aws_config.read_settings(self.settings), self.now)
        self.assertEqual(costs.daily.usd, Decimal(2))
        self.assertEqual(tuple(ledger.CostLedger(self.state).read_snapshot().reconciliations), readings)


    def test_budget_stop_percent_uses_its_source_limit(self) -> None:
        self.replace('budget_stop_percent', '99')
        with self.assertRaises(ValueError):
            _ = aws_config.read_deployment_settings(self.settings)

    def test_durable_decision_check_rejects_a_superseded_decision(self) -> None:
        subject = self.deployment()
        _ = subject.prepare()
        book = ledger.CostLedger(self.state)
        allowed = ledger.spending_guard(self.settings, self.state, 'deployment', clock=lambda: self.now)
        self.assertTrue(book.decision_is_current(allowed))
        self.replace('daily_limit_usd', '1')
        _ = ledger.spending_guard(self.settings, self.state, 'deployment', clock=lambda: self.now, notify=lambda _event: True)
        self.assertFalse(book.decision_is_current(allowed))
        self.assertIsInstance(book.permission_for_decision(allowed), ledger.PermissionUnavailable)


    def test_prepare_reads_the_template_once_and_uses_its_guard_decision(self) -> None:
        original = Path.read_bytes
        reads: list[Path] = []
        def read(path: Path) -> bytes:
            if path == deploy.TEMPLATE:
                reads.append(path)
            return original(path)
        with mock.patch.object(Path, 'read_bytes', read):
            _ = self.deployment().prepare()
        self.assertEqual(reads, [deploy.TEMPLATE])
        self.assertEqual(ledger.mapping(remote.read_record(self.bundle / 'preflight.json')['decision'])['purpose'], 'deployment')

    def test_shared_aws_cli_rejects_a_malformed_stack_reply(self) -> None:
        subject = self.deployment()
        _ = subject.prepare()
        _ = (self.root / 'describe-stacks.json').write_text('[]')
        with self.assertRaisesRegex(aws_target.AwsUnavailable, 'invalid reply'):
            _ = subject.apply(approve_resources=True)
        self.assertEqual(self.commands('deploy'), [])

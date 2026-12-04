"""Verify that every Hana end path cancels each persistent Spot request before it terminates a box.

The fake models the AWS rule behind the 2026-11-04 stray box: a terminated box under a live persistent
request opens that request again, and AWS launches a new box with no tags."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from typing import cast
from unittest import mock

from scripts.aws_target import cloud_gate, deploy, gpu_size_trial, ledger, remote, retained, spot_end
from scripts.aws_target.aws_cli import AwsCli, AwsUnavailable
from scripts.aws_target.cloud_gate_test_support import FakeGateAws
from scripts.aws_target.config import DeploymentSettings
from scripts.aws_target.ledger_test_support import CostFixture

TAG: tuple[str, str] = ('HanaDeployment', 'fixture-deployment')
STACK = 'fixture-hana'
STACK_ID = 'fixture-hana-id'
LIVE = ('pending', 'running', 'stopping', 'stopped', 'shutting-down')
OLD_EVENT = '2020-01-01T00:00:00Z'


@dataclass
class Box:
    state: str
    request: str
    tags: dict[str, str]
    root: str = ''


@dataclass
class Disk:
    state: str
    tags: dict[str, str]


@dataclass
class Request:
    kind: str
    state: str
    instance: str
    tags: dict[str, str]


@dataclass
class FakeEc2:
    """An AWS executor with persistent Spot requests, retained disks and buckets, and a Hana stack.

    A box's root disk is deleted with the box, as the Hana launch template sets."""
    boxes: dict[str, Box] = field(default_factory=dict)
    requests: dict[str, Request] = field(default_factory=dict)
    disks: dict[str, Disk] = field(default_factory=dict)
    buckets: dict[str, list[str]] = field(default_factory=dict)
    resources: dict[str, tuple[str, str]] = field(default_factory=dict)
    events: list[dict[str, str]] = field(default_factory=list)
    deleted_events: list[dict[str, str]] | None = None
    operations: list[str] = field(default_factory=list)
    stack: bool = False
    stack_status: str = 'CREATE_COMPLETE'
    replace: bool = False
    fail_wait: str = ''
    failure: dict[str, str] = field(default_factory=dict)
    raise_once: str = ''
    fail: str = ''
    launch_on_cancel: bool = False
    launch_on_execute: bool = False
    launch_on_delete: bool = False
    count: int = 0
    launch_tokens: dict[str, str] = field(default_factory=dict)
    hidden_launch_reads: int = 0
    hidden_volume_reads: int = 0
    image: str = 'fixture-image'

    def launch(self, *, tagged: bool, request: str = '') -> str:
        self.count += 1
        box = f'box-{self.count}'
        tags = dict([TAG]) if tagged else {}
        if not request:
            request = f'request-{self.count}'
            self.requests[request] = Request('persistent', 'active', box, dict([TAG]))
        self.requests[request].state, self.requests[request].instance = 'active', box
        root = f'root-{self.count}'
        self.disks[root] = Disk('in-use', dict(tags))
        self.boxes[box] = Box('running', request, tags, root)
        return box

    def create_retained(self) -> None:
        """The stack's retained data disk and control bucket, as an execute creates them."""
        self.disks['data-disk'] = Disk('in-use', dict([TAG]))
        self.buckets['control-bucket'] = ['generation', 'permit']
        self.resources = {'DataVolume': ('AWS::EC2::Volume', 'data-disk'), 'ControlBucket': ('AWS::S3::Bucket', 'control-bucket')}

    def roll_back(self) -> None:
        """A rollback keeps every retained resource (DELETE_SKIPPED) and removes it from the stack."""
        now = datetime.now(UTC).isoformat().replace('+00:00', 'Z')
        for logical, (kind, physical) in self.resources.items():
            self.events.append({'LogicalResourceId': logical, 'ResourceType': kind, 'PhysicalResourceId': physical,
                                'ResourceStatus': 'DELETE_SKIPPED', 'Timestamp': now})
            if physical in self.disks:
                self.disks[physical].state = 'available'
        self.resources = {}

    def leftovers(self) -> tuple[list[str], list[str], list[str], list[str], bool]:
        """Every live request, live box, disk and bucket, and whether the stack exists."""
        return self.live_requests(), self.live_boxes(), sorted(self.disks), sorted(self.buckets), self.stack

    def live_requests(self) -> list[str]:
        return [key for key, row in self.requests.items() if row.state in spot_end.LIVE_REQUEST_STATES]

    def live_boxes(self) -> list[str]:
        return [key for key, row in self.boxes.items() if row.state in LIVE]

    def __call__(self, arguments: Sequence[str], *, capture_output: bool, text: bool, timeout: float, check: bool,
                 env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        _ = capture_output, text, timeout, check, env
        offset = list(arguments).index('--region') + 2
        service, operation = arguments[offset], arguments[offset + 1]
        rest = list(arguments[offset + 2:-2])
        label = operation + (' ' + rest[0] if operation == 'wait' else '')
        self.operations.append(label)
        if self.raise_once == label:
            self.raise_once = ''
            raise OSError('fixture local error')
        if self.fail in (operation, label):
            return subprocess.CompletedProcess(list(arguments), 1, '', 'fixture failure')
        value: dict[str, object] = {}
        if operation == 'describe-instances':
            if self.hidden_launch_reads and any(item.startswith('Name=client-token,') for item in rest):
                self.hidden_launch_reads -= 1
                return subprocess.CompletedProcess(list(arguments), 0, '{"Reservations":[]}', '')
            value = {'Reservations': [{'Instances': [
                {'InstanceId': key, 'ImageId': self.image, 'SpotInstanceRequestId': row.request, 'State': {'Name': row.state},
                 'Tags': [{'Key': name, 'Value': tag} for name, tag in row.tags.items()]}
                for key, row in self.boxes.items() if self.matches(rest, key, row)]}]}
        elif operation == 'describe-spot-instance-requests':
            ids = rest[1:] if rest[0] == '--spot-instance-request-ids' else []
            value = {'SpotInstanceRequests': [
                {'SpotInstanceRequestId': key, 'Type': row.kind, 'State': row.state, 'InstanceId': row.instance,
                 'InstanceInterruptionBehavior': 'stop' if row.kind == 'persistent' else 'terminate'}
                for key, row in self.requests.items()
                if (key in ids if ids else row.tags.get(TAG[0]) == TAG[1])]}
        elif operation == 'cancel-spot-instance-requests':
            for key in rest[1:]:
                if self.launch_on_cancel and self.requests[key].state == 'open':
                    _ = self.launch(tagged=False, request=key)
                self.requests[key].state = 'cancelled'
        elif operation == 'terminate-instances':
            for key in rest[1:]:
                row = self.boxes[key]
                row.state = 'terminated'
                del self.disks[row.root]
                request = self.requests.get(row.request)
                if request and request.kind == 'persistent' and request.state == 'active':
                    # AWS opens the persistent request again and launches a box with no tags.
                    request.state = 'open'
                    _ = self.launch(tagged=False, request=row.request)
        elif operation == 'describe-stacks':
            if not self.stack:
                return subprocess.CompletedProcess(list(arguments), 255, '', 'ValidationError: Stack does not exist')
            value = {'Stacks': [{'StackId': STACK_ID, 'StackStatus': self.stack_status, 'Outputs': []}]}
        elif operation == 'describe-change-set':
            change = {'ResourceChange': {'LogicalResourceId': 'Instance', 'ResourceType': 'AWS::EC2::Instance',
                                         'Action': 'Modify', 'Replacement': 'True' if self.replace else 'False'}}
            value = {'Status': 'CREATE_COMPLETE', 'Changes': [change]}
        elif operation == 'execute-change-set':
            self.stack = True
            if self.launch_on_execute:
                self.create_retained()
                _ = self.launch(tagged=True)
        elif operation == 'delete-stack':
            if self.stack:
                if self.launch_on_delete:
                    _ = self.launch(tagged=True)
                self.roll_back()
                self.deleted_events = self.events
                self.stack = False
                self.events = []
        elif operation == 'wait' and rest[0] == self.fail_wait:
            if self.failure:
                self.events.append({**self.failure, 'Timestamp': datetime.now(UTC).isoformat()})
            self.roll_back()
            if rest[0] == 'stack-create-complete':
                self.stack_status = 'ROLLBACK_COMPLETE'
            return subprocess.CompletedProcess(list(arguments), 255, '', 'Waiter failed: fixture rollback')
        elif operation == 'describe-stack-resources' and not self.stack:
            return subprocess.CompletedProcess(list(arguments), 255, '', 'ValidationError: Stack does not exist')
        elif operation == 'describe-stack-resources':
            value = {'StackResources': [{'LogicalResourceId': logical, 'ResourceType': kind, 'PhysicalResourceId': physical}
                                        for logical, (kind, physical) in self.resources.items()]}
        elif operation == 'describe-stack-events':
            if self.stack:
                value = {'StackEvents': self.events}
            elif rest[1] == STACK_ID and self.deleted_events is not None:
                value = {'StackEvents': self.deleted_events}
            else:
                return subprocess.CompletedProcess(list(arguments), 255, '', 'ValidationError: Stack does not exist')
        elif operation == 'describe-volumes':
            if self.hidden_volume_reads:
                self.hidden_volume_reads -= 1
                return subprocess.CompletedProcess(list(arguments), 0, '{"Volumes":[]}', '')
            tags = dict(item.removeprefix('Name=tag:').split(',Values=') for item in rest[1:])
            value = {'Volumes': [{'VolumeId': key, 'State': row.state} for key, row in self.disks.items()
                                 if all(row.tags.get(name) == tag for name, tag in tags.items())]}
        elif operation == 'delete-volume':
            if self.disks.get(rest[1], Disk('', {})).state != 'available':
                return subprocess.CompletedProcess(list(arguments), 255, '', 'InvalidVolume.NotFound or in use')
            del self.disks[rest[1]]
        elif service == 's3api' and rest[1] not in self.buckets:
            return subprocess.CompletedProcess(list(arguments), 255, '', 'NoSuchBucket')
        elif operation == 'list-objects-v2':
            value = {'Contents': [{'Key': key} for key in self.buckets[rest[1]]]} if self.buckets[rest[1]] else {}
        elif operation == 'delete-objects':
            gone = {ledger.text(row, 'Key') for row in ledger.rows(ledger.mapping(cast(object, json.loads(rest[3]))), 'Objects')}
            self.buckets[rest[1]] = [key for key in self.buckets[rest[1]] if key not in gone]
        elif operation == 'delete-bucket':
            if self.buckets[rest[1]]:
                return subprocess.CompletedProcess(list(arguments), 255, '', 'BucketNotEmpty')
            del self.buckets[rest[1]]
        elif operation not in ('wait', 'create-change-set', 'delete-change-set'):
            raise AssertionError('Unexpected fake AWS operation: ' + operation)
        return subprocess.CompletedProcess(list(arguments), 0, json.dumps(value), '')

    def matches(self, arguments: list[str], instance: str, row: Box) -> bool:
        for item in arguments[1:]:
            name, _, values = item.removeprefix('Name=').partition(',Values=')
            allowed = values.split(',')
            if name == 'instance-state-name' and row.state not in allowed:
                return False
            if name == 'spot-instance-request-id' and row.request not in allowed:
                return False
            if name == 'instance-id' and instance not in allowed:
                return False
            if name == 'client-token' and self.launch_tokens.get(instance) not in allowed:
                return False
            if name.startswith('tag:') and row.tags.get(name.removeprefix('tag:')) not in allowed:
                return False
        return True


class SpotEndTests(CostFixture):
    def api(self, fake: FakeEc2) -> AwsCli:
        return AwsCli('fixture-admin', 'us-east-2', 1, fake)

    def test_terminate_before_cancel_leaves_an_open_request_and_a_new_box(self) -> None:
        fake = FakeEc2()
        box = fake.launch(tagged=True)
        _ = self.api(fake).call('terminate-instances', '--instance-ids', box)
        self.assertEqual(len(fake.live_requests()), 1)
        self.assertEqual(len(fake.live_boxes()), 1)
        self.assertEqual(fake.boxes[fake.live_boxes()[0]].tags, {})

    def test_end_boxes_cancels_before_terminate_and_leaves_nothing_live(self) -> None:
        fake = FakeEc2()
        _ = fake.launch(tagged=True)
        self.assertEqual(spot_end.end_boxes(self.api(fake), TAG), 1)
        self.assertLess(fake.operations.index('cancel-spot-instance-requests'), fake.operations.index('terminate-instances'))
        self.assertEqual((fake.live_requests(), fake.live_boxes()), ([], []))

    def test_end_boxes_finds_an_untagged_box_a_request_launched_again(self) -> None:
        fake = FakeEc2()
        box = fake.launch(tagged=True)
        fake.boxes[box].state = 'terminated'
        fake.requests[fake.boxes[box].request].state = 'open'
        _ = fake.launch(tagged=False, request=fake.boxes[box].request)
        self.assertEqual(spot_end.end_boxes(self.api(fake), TAG), 1)
        self.assertEqual((fake.live_requests(), fake.live_boxes()), ([], []))

    def test_end_boxes_reads_again_after_a_launch_between_the_cancel_and_the_terminate(self) -> None:
        fake = FakeEc2(launch_on_cancel=True)
        box = fake.launch(tagged=True)
        fake.boxes[box].state = 'terminated'
        fake.requests[fake.boxes[box].request].state = 'open'
        self.assertEqual(spot_end.end_boxes(self.api(fake), TAG), 1)
        self.assertEqual((fake.live_requests(), fake.live_boxes()), ([], []))

    def test_end_boxes_finds_an_untagged_request_from_the_box(self) -> None:
        fake = FakeEc2()
        box = fake.launch(tagged=True)
        fake.requests[fake.boxes[box].request].tags.clear()
        self.assertEqual(spot_end.end_boxes(self.api(fake), TAG), 1)
        self.assertEqual((fake.live_requests(), fake.live_boxes()), ([], []))

    def test_a_failed_cancel_terminates_nothing(self) -> None:
        fake = FakeEc2(fail='cancel-spot-instance-requests')
        _ = fake.launch(tagged=True)
        with self.assertRaises(AwsUnavailable):
            _ = spot_end.end_boxes(self.api(fake), TAG)
        self.assertNotIn('terminate-instances', fake.operations)
        self.assertEqual(len(fake.live_boxes()), 1)

    def test_end_boxes_keeps_only_the_named_box_and_its_request(self) -> None:
        fake = FakeEc2()
        kept = fake.launch(tagged=True)
        _ = fake.launch(tagged=True)
        self.assertEqual(spot_end.end_boxes(self.api(fake), TAG, keep=kept), 1)
        self.assertEqual(fake.live_boxes(), [kept])
        self.assertEqual(fake.live_requests(), [fake.boxes[kept].request])

    def hana_settings(self) -> DeploymentSettings:
        return cast(DeploymentSettings, cast(object, SimpleNamespace(stack_name=STACK, profile='fixture-admin', region='us-east-2', timeout_s=1)))

    def subject(self, fake: FakeEc2) -> deploy.Deployment:
        return deploy.Deployment(self.settings, self.state, self.root / 'output', execute=fake)

    def change(self, fake: FakeEc2, keep: str = '') -> None:
        subject = self.subject(fake)
        template = self.root / 'template.json'
        _ = template.write_text('{"Resources":{}}')
        subject._hana_stack_change(self.api(fake), self.hana_settings(), template,  # pyright: ignore[reportPrivateUsage]
                                   {'DeploymentId': TAG[1]}, keep=keep)

    def test_a_failed_create_leaves_no_request_box_disk_bucket_or_stack(self) -> None:
        fake = FakeEc2(launch_on_execute=True, fail_wait='stack-create-complete')
        # A disk that an earlier rollback kept, outside this change, stays.
        fake.disks['other-disk'] = Disk('available', {})
        fake.events.append({'LogicalResourceId': 'DataVolume', 'ResourceType': retained.VOLUME,
                            'PhysicalResourceId': 'other-disk', 'ResourceStatus': 'DELETE_SKIPPED', 'Timestamp': OLD_EVENT})
        with self.assertRaisesRegex(AwsUnavailable, 'ended 1 Spot boxes and their requests, and deleted 1 disks and 1 buckets'):
            self.change(fake)
        self.assertEqual(fake.leftovers(), ([], [], ['other-disk'], [], False))
        self.assertLess(fake.operations.index('describe-stack-events'), fake.operations.index('delete-stack'))
        deleted = fake.operations.index('wait stack-delete-complete')
        self.assertLess(fake.operations.index('describe-stack-events', deleted + 1),
                        fake.operations.index('delete-volume'))

    def test_a_failed_create_names_each_failed_resource_and_its_reason(self) -> None:
        fake = FakeEc2(launch_on_execute=True, fail_wait='stack-create-complete',
                       failure={'LogicalResourceId': 'Instance', 'ResourceType': 'AWS::EC2::Instance',
                                'ResourceStatus': 'CREATE_FAILED', 'ResourceStatusReason': 'Fixture Spot price too low'})
        fake.events.append({'LogicalResourceId': 'Old', 'ResourceType': 'AWS::S3::Bucket',
                            'ResourceStatus': 'CREATE_FAILED', 'ResourceStatusReason': 'Old reason', 'Timestamp': OLD_EVENT})
        with self.assertRaises(AwsUnavailable) as raised:
            self.change(fake)
        text = str(raised.exception)
        self.assertIn('Waiter failed: fixture rollback\nInstance (AWS::EC2::Instance): CREATE_FAILED: Fixture Spot price too low\n'
                      + 'the failed Hana change ended 1 Spot boxes', text)
        self.assertNotIn('Old reason', text)
        self.assertEqual(fake.operations.index('describe-stack-events'), fake.operations.index('wait stack-create-complete') + 1)

    def test_an_unreadable_event_list_keeps_the_error_and_the_cleanup(self) -> None:
        fake = FakeEc2(launch_on_execute=True, fail_wait='stack-create-complete', raise_once='describe-stack-events')
        with self.assertRaises(AwsUnavailable) as raised:
            self.change(fake)
        self.assertIn('Waiter failed: fixture rollback\nstack events are unavailable\n'
                      + 'the failed Hana change ended 1 Spot boxes', str(raised.exception))
        self.assertEqual(fake.leftovers(), ([], [], [], [], False))

    def test_rollback_of_a_failed_update_keeps_only_the_recorded_box(self) -> None:
        fake = FakeEc2(stack=True, launch_on_execute=True, fail_wait='stack-update-complete')
        kept = fake.launch(tagged=True)
        with self.assertRaisesRegex(AwsUnavailable, 'ended 1 Spot boxes'):
            self.change(fake, kept)
        self.assertEqual(fake.live_boxes(), [kept])
        self.assertEqual(fake.live_requests(), [fake.boxes[kept].request])
        # The kept box keeps its root disk; the rollback's disk and bucket are deleted.
        self.assertEqual((sorted(fake.disks), fake.buckets), ([fake.boxes[kept].root], {}))
        self.assertTrue(fake.stack)

    def test_replace_is_refused_before_any_change(self) -> None:
        fake = FakeEc2(stack=True, replace=True)
        kept = fake.launch(tagged=True)
        with self.assertRaisesRegex(deploy.DeploymentRefused, 'refuses replacement: Instance'):
            self.change(fake, kept)
        self.assertNotIn('execute-change-set', fake.operations)
        self.assertIn('delete-change-set', fake.operations)
        self.assertEqual(fake.live_boxes(), [kept])
        self.assertEqual(fake.live_requests(), [fake.boxes[kept].request])

    def test_teardown_ends_boxes_before_and_after_the_stack_delete(self) -> None:
        fake = FakeEc2(stack=True, launch_on_delete=True)
        fake.create_retained()
        box = fake.launch(tagged=True)
        fake.boxes[box].state = 'stopped'
        hana = self.state / 'hana'
        hana.mkdir()
        _ = (hana / 'setup.json').write_text(json.dumps({'deployment': TAG[1], 'stack': STACK, 'data_volume': 'data-disk',
                                                         'bucket': 'control-bucket'}))
        _ = (hana / 'lifecycle.json').write_text('{}')
        subject = self.subject(fake)
        with mock.patch.object(subject, '_check_credentials'), mock.patch.object(subject, '_api', return_value=self.api(fake)), \
                mock.patch.object(subject, '_hana_inputs', return_value=(self.hana_settings(), {}, b'')), \
                mock.patch('sys.stdout', new_callable=StringIO) as output:
            self.assertTrue(subject.hana_down(approve_destroy=True))
        self.assertEqual((fake.live_requests(), fake.live_boxes()), ([], []))
        self.assertLess(fake.operations.index('cancel-spot-instance-requests'), fake.operations.index('terminate-instances'))
        self.assertLess(fake.operations.index('wait instance-terminated'), fake.operations.index('delete-stack'))
        deleted = fake.operations.index('wait stack-delete-complete')
        ended_late = fake.operations.index('wait instance-terminated', deleted + 1)
        self.assertLess(ended_late, fake.operations.index('delete-volume'))
        self.assertIn('2 Spot boxes ended', output.getvalue())
        self.assertEqual(fake.leftovers(), ([], [], [], [], False))
        self.assertEqual(sorted(path.name for path in hana.iterdir()), [])

    def test_teardown_without_approval_changes_nothing(self) -> None:
        fake = FakeEc2()
        with mock.patch('sys.stdout', new_callable=StringIO):
            self.assertTrue(self.subject(fake).hana_down())
        self.assertEqual(fake.operations, [])


class OneTimeLaunchTests(CostFixture):
    def test_only_hana_uses_a_persistent_spot_request(self) -> None:
        gate = ledger.mapping(remote.read_record(deploy.TEMPLATE)['Resources'])
        for name, resource in gate.items():
            data = ledger.mapping(ledger.mapping(resource).get('Properties', {})).get('LaunchTemplateData')
            if data is None:
                continue
            options = ledger.mapping(ledger.mapping(ledger.mapping(data)['InstanceMarketOptions'])['SpotOptions'])
            self.assertEqual((options['SpotInstanceType'], options['InstanceInterruptionBehavior']), ('one-time', 'terminate'), name)
        self.assertEqual(sorted(gate.keys() & {'Instance', 'LaunchTemplate', 'DataVolume'}), [])

    def test_hana_root_disk_is_deleted_with_its_box(self) -> None:
        hana = ledger.mapping(remote.read_record(deploy.HANA_TEMPLATE)['Resources'])
        data = ledger.mapping(ledger.mapping(ledger.mapping(hana['LaunchTemplate'])['Properties'])['LaunchTemplateData'])
        disks = [ledger.mapping(ledger.mapping(row)['Ebs']) for row in ledger.rows(data, 'BlockDeviceMappings')]
        self.assertEqual([disk['DeleteOnTermination'] for disk in disks], [True])

    def test_gate_launches_keep_the_template_market_options(self) -> None:
        source = (Path(deploy.__file__).parent / 'cloud_gate.py').read_text()
        cap = '0.95'
        self.configure_targets(f'cap.claude-aws.claude_commands={cap}')
        self.configure_gate('machines=m7a.8xlarge cpu 32')
        now = int(datetime(2026, 1, 15, 1, tzinfo=UTC).timestamp())
        folder = self.root / 'attempt'
        folder.mkdir()
        request: dict[str, object] = {'attempt': folder.name, 'commit': 'commit', 'tree': 'tree',
            'mode': 'gate', 'origin': '/fixture', 'modules': [], 'named_modules': True,
            'expires': now + 1200, 'module_time_limit_s': 1800, 'source_key': ''}
        deployment: dict[str, object] = {'deployment_id': 'fixture', 'bucket': 'fixture-bucket',
            'revision': 'fixture-revision', 'regions': [{'region': 'fixture-region',
                'template': 'fixture-template', 'version': '1', 'security_group': 'fixture-group',
                'subnets': [{'id': 'fixture-a', 'zone': 'a'}, {'id': 'fixture-b', 'zone': 'b'}]}]}
        book = ledger.CostLedger(self.state)
        book.record_inventory(ledger.ResourceInventory(now - 1,
            (ledger.PricedResource('fixture-fixed', Decimal(0)),), 'fixture'))
        booking = ledger.gate_booking(cloud_gate.settings(), folder.name, now, now + 1200)
        self.assertIsInstance(book.reserve_gate(self.settings, booking), ledger.GateReserved)
        fake = FakeGateAws()
        fake.refusals = ['InsufficientInstanceCapacity', 'An error occurred (InternalFailure)']
        worker = cloud_gate.GateWorker(AwsCli('fixture', 'fixture-region', 1, execute=fake),
            book, self.settings, folder / 'reservation', clock=lambda: now)
        self.assertEqual(worker.launch(folder, request, deployment), 'i-fixture')
        self.assertEqual(len(fake.launches), 3)
        for launch in fake.launches:
            options = ledger.mapping(ledger.mapping(launch['InstanceMarketOptions'])['SpotOptions'])
            self.assertEqual(options.get('SpotInstanceType'), 'one-time')
            self.assertEqual(options.get('InstanceInterruptionBehavior'), 'terminate')
            self.assertEqual(options.get('MaxPrice'), cap)
        self.assertNotIn('persistent', source)

    def test_gpu_size_trial_launches_one_time_spot_with_terminate(self) -> None:
        source = Path(gpu_size_trial.__file__).read_text()
        self.assertIn("'SpotInstanceType': 'one-time'", source)
        self.assertIn("'InstanceInterruptionBehavior': 'terminate'", source)
        self.assertNotIn("'persistent'", source)

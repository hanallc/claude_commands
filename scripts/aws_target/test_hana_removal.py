"""Test the old Hana removal with a local AWS transport."""
from collections.abc import Sequence
import json
from pathlib import Path
import subprocess
from contextlib import redirect_stdout
from io import StringIO

from scripts.aws_target import hana_removal
from scripts.aws_target.aws_cli import AwsCli
from scripts.aws_target.ledger_test_support import CostFixture
from scripts.lib.atomic_file import write_text_atomic

REGION = 'us-east-2'
TAG = ('BuildTarget', 'aws-build')
MUTATIONS = frozenset({'cancel-spot-instance-requests', 'terminate-instances', 'delete-volume', 'delete-stack',
                       'delete-objects', 'delete-bucket', 'deregister-image', 'delete-snapshot'})
SETUP = {'region': REGION, 'stack': 'hana-build', 'deployment': 'dep', 'instance': 'i-hana', 'spot_request': 'sir-hana',
         'data_volume': 'vol-hana', 'bucket': 'hana-build-controlbucket-x', 'image': 'ami-hana'}


class FakeHanaAws:
    """Hold the live Hana parts and answer the AWS calls that remove them."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.request_state: str | None = 'active'
        self.boxes: dict[str, str] = {'i-hana': 'stopped'}
        self.volume: bool = True
        self.stack: bool = True
        self.bucket_keys: list[str] | None = ['control/a', 'control/b']
        self.images: list[dict[str, object]] = [{
            'ImageId': 'ami-hana', 'Name': 'nixos-hana-x', 'CreationDate': '2026-11-18T00:00:00.000Z',
            'Tags': [{'Key': TAG[0], 'Value': TAG[1]}],
            'BlockDeviceMappings': [{'Ebs': {'SnapshotId': 'snap-hana', 'VolumeSize': 8}}]}]

    def mutations(self) -> list[str]:
        return [call[1] for call in self.calls if call[1] in MUTATIONS]

    def execute(self, arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
        args = list(arguments)
        operation = args[6]
        self.calls.append(args[5:])

        def gone(message: str) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(arguments, 254, '', message)

        reply: dict[str, object] = {}
        if operation == 'get-caller-identity':
            reply = {'Account': '0' * 12}
        elif operation == 'describe-spot-instance-requests':
            if self.request_state is None:
                return gone('InvalidSpotInstanceRequestID.NotFound')
            reply = {'SpotInstanceRequests': [{'SpotInstanceRequestId': 'sir-hana', 'State': self.request_state}]}
        elif operation == 'cancel-spot-instance-requests':
            self.request_state = 'cancelled'
        elif operation == 'describe-instances':
            rows = [{'InstanceId': box, 'ImageId': 'ami-hana', 'State': {'Name': state}, 'InstanceType': 'r6i.large'}
                    for box, state in self.boxes.items()]
            reply = {'Reservations': [{'Instances': rows}] if rows else []}
        elif operation == 'terminate-instances':
            # A live persistent request starts the box again.
            if self.request_state != 'active':
                self.boxes.clear()
        elif operation == 'describe-volumes':
            if not self.volume:
                return gone('InvalidVolume.NotFound')
            reply = {'Volumes': [{'VolumeId': 'vol-hana', 'State': 'available', 'Size': 500, 'VolumeType': 'gp3',
                                  'Tags': [{'Key': 'HanaDeployment', 'Value': 'dep'}]}]}
        elif operation == 'delete-volume':
            self.volume = False
        elif operation == 'describe-stacks':
            if not self.stack:
                return gone('Stack with id hana-build does not exist')
            reply = {'Stacks': [{'StackStatus': 'CREATE_COMPLETE'}]}
        elif operation == 'delete-stack':
            self.stack = False
        elif operation == 'get-bucket-tagging':
            if self.bucket_keys is None:
                return gone('NoSuchBucket')
            reply = {'TagSet': [{'Key': 'HanaDeployment', 'Value': 'dep'}, {'Key': 'Workload', 'Value': 'hana'}]}
        elif operation == 'list-objects-v2':
            reply = {'Contents': [{'Key': key} for key in self.bucket_keys or []]} if self.bucket_keys else {}
        elif operation == 'delete-objects':
            self.bucket_keys = []
        elif operation == 'delete-bucket':
            self.bucket_keys = None
        elif operation == 'describe-images':
            reply = {'Images': self.images}
        elif operation == 'deregister-image':
            self.images = [row for row in self.images if row['ImageId'] != args[8]]
        elif operation not in ('wait', 'delete-snapshot'):
            raise AssertionError(args)
        return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')


def save_setup(directory: Path, **changes: str) -> None:
    write_text_atomic(directory / 'hana' / 'setup.json', json.dumps({**SETUP, **changes}) + '\n')
    write_text_atomic(directory / 'hana' / 'image.json', json.dumps({'image': 'ami-hana'}) + '\n')


class HanaRemovalTests(CostFixture):
    def parts(self) -> hana_removal.HanaParts:
        parts = hana_removal.saved_parts(self.state, 'gate-stack')
        assert parts is not None
        return parts

    def test_list_reads_only_and_names_every_part(self) -> None:
        save_setup(self.state)
        before = {path: path.read_bytes() for path in self.state.rglob('*') if path.is_file()}
        fake = FakeHanaAws()
        with redirect_stdout(StringIO()) as output:
            hana_removal.list_parts(AwsCli('fixture', REGION, 1, execute=fake.execute), self.parts(), TAG)
        self.assertEqual(fake.mutations(), [])
        self.assertEqual({path: path.read_bytes() for path in self.state.rglob('*') if path.is_file()}, before)
        self.assertEqual(output.getvalue().splitlines(), [
            f'down --workload hana: Hana parts in {REGION}; this list removes nothing',
            'Spot request sir-hana: active',
            'Hana box i-hana: stopped, r6i.large; no compute charge while stopped',
            'Data disk vol-hana: available, 500 GiB gp3',
            'Stack hana-build: CREATE_COMPLETE',
            'Control bucket hana-build-controlbucket-x: 2 objects',
            'Image ami-hana nixos-hana-x: snapshots snap-hana (8 GiB)',
            'Monthly cost: not known here; the disk and snapshot sizes are above.',
            hana_removal.APPROVAL])

    def test_remove_cancels_the_request_before_it_ends_the_box_and_deletes_the_rest(self) -> None:
        save_setup(self.state)
        fake = FakeHanaAws()
        api = AwsCli('fixture', REGION, 1, execute=fake.execute)
        with redirect_stdout(StringIO()):
            hana_removal.remove(api, self.parts(), TAG, self.state, wait_s=1)
        self.assertEqual(fake.mutations(), ['cancel-spot-instance-requests', 'terminate-instances', 'delete-volume',
                                            'delete-stack', 'delete-objects', 'delete-bucket', 'deregister-image',
                                            'delete-snapshot'])
        self.assertFalse((self.state / 'hana').exists())
        # A second run after a partial failure finds every part gone and removes nothing.
        save_setup(self.state)
        fake.calls.clear()
        with redirect_stdout(StringIO()):
            hana_removal.remove(api, self.parts(), TAG, self.state, wait_s=1)
        self.assertEqual(fake.mutations(), [])

    def test_saved_identity_must_not_name_the_gate_stack_or_a_foreign_bucket(self) -> None:
        for changes, reason in (({'stack': 'gate-stack'}, 'names the gate stack'),
                                ({'bucket': 'gate-stack-bucket'}, 'does not belong to the Hana stack'),
                                ({'deployment': ''}, 'lacks the region, stack, or deployment')):
            with self.subTest(reason=reason):
                save_setup(self.state, **changes)
                with self.assertRaisesRegex(hana_removal.HanaRemovalRefused, reason):
                    _ = hana_removal.saved_parts(self.state, 'gate-stack')

"""Remove the target while retaining its spending evidence and encrypted credentials."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from decimal import Decimal
from io import StringIO
import json
import shutil
from pathlib import Path
import subprocess
import time
from typing import cast, final

from scripts.aws_target import admin_secrets, box, ledger, remote
from scripts.aws_target.aws_target import AwsCli, AwsExecutor, AwsUnavailable, control_lock
from scripts.aws_target.config import deployment_record
from scripts.lib import conf, process_stop
from scripts.lib.atomic_file import write_bytes_atomic, write_text_atomic
from scripts.lib.file_lock import exclusive
from scripts.mac_test import mac_test

from scripts.aws_target.controller_lock import ledger_writer

LEDGER_WRITER_PROTOCOL = 3


GATE_BUCKET_DELETE_BATCH_SIZE = 500
GATE_BUCKET_DELETE_RETRIES = 3
NO_IMAGE_REMOVALS: frozenset[str] = frozenset()


DRY_RUN = '''down would disable AWS routing and aws-target.service.
down refuses while an AWS job still runs. Kept claims do not delay down.
down would delete the aws-build Tailscale device and keep tag:build-aws policy rules.
down would delete all scaler access keys and remove only the scaler credential profile.
down would remove regional gate stacks before the home foundation stack.
down would delete the contents of the home gate bucket.
down would remove the foundation stack and retained Budget.
down would delete the data volume. The /home build cache is lost.
down would delete only gate images named in --image-removal-list and their snapshots.
down would remove deployment.json, gate-deployment.json, up.json, setup proofs, and the prepared bundle.
down keeps the spend ledger, charge history, disabled routing.json, admin.gpg, and the box image.
Run deploy.py down --approve-destroy to remove the target.'''

IMAGES_DRY_RUN = '''remove-images would switch the home gates to the official NixOS image when the list names the active image.
remove-images would keep the old image launchable until gate-deployment.json names the official image.
remove-images would delete only images named in --image-removal-list and their snapshots.
Run deploy.py remove-images --approve-destroy --image-removal-list FILE to stop the snapshot charges.'''


@final
class ImageRemovalList:
    """Approve exact image names and report each retained name once per region."""

    def __init__(self, names: frozenset[str] | None = None) -> None:
        self.supplied = names is not None
        self.names = names if names is not None else NO_IMAGE_REMOVALS
        self.kept: set[tuple[str, str]] = set()

    def allows(self, name: str, region: str) -> bool:
        if name and name in self.names:
            return True
        self.report_kept(name, region, 'not in the image removal list')
        return False

    def report_kept(self, name: str, region: str, reason: str) -> None:
        label = name or 'unknown image name'
        if (region, label) not in self.kept:
            self.kept.add((region, label))
            print(f'kept: {label} in {region}: {reason}', flush=True)

@dataclass(frozen=True)
class RemovalIdentity:
    stack: str
    region: str
    account_id: str = ''
    stack_id: str = ''
    deployment_id: str = ''
    instance: str = ''
    volume: str = ''
    budget: str = ''


@dataclass(frozen=True)
class SavedNode:
    node_id: str


@dataclass(frozen=True)
class NeverJoined:
    pass


@final
class TargetRemoval:
    def __init__(self, settings: Path, directory: Path, output: Path, admin: admin_secrets.AdminSecretSession,
                 api: AwsCli, execute: AwsExecutor, *, tailnet: box.TailnetTransport = box.tailnet_request,
                 pause: Callable[[float], object] = time.sleep, clock: Callable[[], float] = time.time,
                 image_removal: ImageRemovalList | None = None) -> None:
        self.settings = settings
        self.directory = directory
        self.output = output
        self.admin = admin
        self.api = api
        self.execute = execute
        self.tailnet = box.Tailnet(settings, admin, tailnet)
        self.pause = pause
        self.clock = clock
        self.image_removal = image_removal if image_removal is not None else ImageRemovalList()
        self.identity = RemovalIdentity(conf.read(settings).text('stack_name'), conf.read(settings).text('region'))
        self.saved: dict[str, object] = {}

    def _wait(self, check: Callable[[], bool], reason: str) -> None:
        deadline = time.monotonic() + conf.read(self.settings).whole('box_setup_timeout_s')
        while not check():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError(reason)
            _ = self.pause(min(conf.read(self.settings).number('box_check_delay_s'), remaining))

    def _user_systemctl(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return self.execute(['systemctl', '--user', *arguments], capture_output=True, text=True,
                            timeout=conf.read(self.settings).whole('deployment_timeout_s'), check=False,
                            env=process_stop.user_systemd_environment())

    def routing(self) -> bool:
        changed = box.close_routing(self.settings)
        paths = box.builder_state_paths()
        enabled = self._user_systemctl('is-enabled', 'aws-target.service')
        active = self._user_systemctl('is-active', 'aws-target.service')
        if enabled.stdout.strip() not in ('disabled', 'not-found') or active.stdout.strip() not in ('inactive', 'unknown'):
            result = self._user_systemctl('disable', '--now', 'aws-target.service')
            if result.returncode:
                raise ValueError('could not disable aws-target.service; routing remains disabled')
            changed = True
        with mac_test.locked(paths.lock):
            if box.running_claims(paths):
                raise ValueError('AWS claims remain live; routing is disabled; retry after their completion')
        return changed

    def _device_identity(self) -> SavedNode | NeverJoined:
        node = str(self.saved.get('tailscale_node_id', ''))
        if not node:
            path = self.directory / 'up.json'
            stages = remote.read_record(path) if path.exists() else {}
            joined = ledger.mapping(stages.get('box-join', {})).get('status') in ('done', 'present')
            devices = ledger.rows(self.tailnet.call('GET', 'devices').value, 'devices')
            matches = [device for device in devices if device.get('hostname') == 'aws-build'
                       and 'tag:build-aws' in box.public_strings(device.get('tags', []))]
            if not joined and not matches:
                return NeverJoined()
            raise ValueError('missing saved Tailscale node id; run deploy.py up once to record it')
        if self.saved.get('tailscale_instance_id') != self.identity.instance:
            raise ValueError('the saved Tailscale instance differs; run deploy.py up once to record it')
        return SavedNode(node)

    def devices(self) -> bool | NeverJoined:
        identity = self._device_identity()
        if isinstance(identity, NeverJoined):
            self.remember()
            return identity
        devices = ledger.rows(self.tailnet.call('GET', 'devices').value, 'devices')
        matches = [device for device in devices if device.get('nodeId', device.get('id')) == identity.node_id]
        if len(matches) > 1:
            raise ValueError('multiple devices have the saved Tailscale node id')
        if not matches:
            self.remember()
            return False
        device = matches[0]
        if 'tag:build-aws' not in box.public_strings(device.get('tags', [])):
            raise ValueError('the saved Tailscale device lacks tag:build-aws')
        self.remember()
        self.tailnet.delete_device(ledger.text(device, 'id'))
        return True

    def _scaler_user(self) -> str:
        identity = ledger.mapping(self.saved.get('scaler_user', {}))
        if not identity and self._stack().get('StackStatus') == 'REVIEW_IN_PROGRESS':
            return ''
        if not identity:
            raise ValueError('missing saved scaler identity; run deploy.py up once to record it')
        name = ledger.text(identity, 'name')
        resource: dict[str, object] = {}
        if self._stack():
            resource = ledger.mapping(self.api.call('describe-stack-resource', '--stack-name', self.identity.stack_id,
                                                   '--logical-resource-id', 'ScalerUser', service='cloudformation').get('StackResourceDetail'))
            if resource.get('PhysicalResourceId') != name:
                raise ValueError('the stack scaler resource differs from its saved identity')
        try:
            user = ledger.mapping(self.api.call('get-user', '--user-name', name, service='iam').get('User'))
        except AwsUnavailable as error:
            if 'NoSuchEntity' in str(error) and (
                    resource.get('ResourceStatus') == 'DELETE_COMPLETE' and self._has_matching_journal()
                    or not self._stack()):
                return ''
            raise
        if user.get('Arn') != identity.get('arn') or user.get('UserId') != identity.get('user_id'):
            raise ValueError('the scaler ARN or UserId differs from its saved identity')
        return name

    def scaler(self) -> bool:
        user = self._scaler_user()
        reply: dict[str, object]
        changed = False
        try:
            reply = self.api.call('list-access-keys', '--user-name', user, service='iam') if user else {'AccessKeyMetadata': []}
        except AwsUnavailable as error:
            if 'NoSuchEntity' not in str(error):
                raise
            reply = {'AccessKeyMetadata': []}
        for key in ledger.rows(reply, 'AccessKeyMetadata'):
            _ = self.api.call('delete-access-key', '--user-name', user,
                              '--access-key-id', ledger.text(key, 'AccessKeyId'), service='iam')
            changed = True
        path = admin_secrets.credentials_file()
        profiles = admin_secrets.read_profiles(path)
        if profiles.remove_section(conf.read(self.settings).text('credentials_profile')):
            content = StringIO()
            profiles.write(content)
            write_bytes_atomic(path, content.getvalue().encode(), mode=0o600)
            changed = True
        return changed

    def _stack(self) -> dict[str, object]:
        try:
            reply = self.api.call('describe-stacks', '--stack-name', self.identity.stack_id, service='cloudformation')
        except AwsUnavailable as error:
            if 'ValidationError' in str(error) and 'does not exist' in str(error):
                return {}
            raise
        stacks = ledger.rows(reply, 'Stacks')
        if len(stacks) != 1:
            raise ValueError('down requires one stack')
        if stacks[0].get('StackId') != self.identity.stack_id:
            raise ValueError('the live StackId differs from its saved identity')
        return {} if stacks[0].get('StackStatus') == 'DELETE_COMPLETE' else stacks[0]

    def _outputs(self, stack: dict[str, object]) -> dict[str, str]:
        return {ledger.text(row, 'OutputKey'): ledger.text(row, 'OutputValue') for row in stack_outputs(stack)
                if row.get('OutputKey') in ('InstanceId', 'DataVolumeId', 'BudgetName', 'ComputeEnabled')}

    def verify(self) -> bool:
        self.saved = deployment_record(self.directory)
        receipt = self.directory / 'down-complete.json'
        builder_receipt = self.directory / 'builder-removal.json'
        if builder_receipt.exists() and ledger.mapping(self.saved.get('outputs', {})).get('ComputeEnabled', 'false') == 'false':
            previous = remote.read_record(builder_receipt)
            outputs = ledger.mapping(self.saved.get('outputs', {})).copy()
            previous_outputs = ledger.mapping(previous.get('outputs', {}))
            self.saved['data_volume_id'] = (self.saved.get('data_volume_id') or outputs.get('DataVolumeId')
                                           or previous.get('data_volume_id') or previous_outputs.get('DataVolumeId', ''))
            if not outputs.get('DataVolumeId'):
                outputs['DataVolumeId'] = self.saved['data_volume_id']
            if not outputs.get('InstanceId'):
                outputs['InstanceId'] = previous_outputs.get('InstanceId', '')
            self.saved['outputs'] = outputs
        complete = not self.saved and receipt.exists()
        if complete:
            self.saved = remote.read_record(receipt)
        if not self.saved:
            raise ValueError('down requires a saved deployment identity; run deploy.py up once to record it')
        saved = self.saved
        for key in ('account_id', 'region', 'stack', 'stack_id', 'deployment_id'):
            value = saved.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f'missing saved {key}; run deploy.py up once to record it')
        account = ledger.text(self.api.call('get-caller-identity', service='sts'), 'Account')
        if (saved.get('account_id') != account or saved.get('region') != self.identity.region
                or saved.get('stack') != self.identity.stack):
            raise ValueError('the caller account, region, or stack differs from the deployment record')
        stack_id = ledger.text(saved, 'stack_id')
        deployment_id = ledger.text(saved, 'deployment_id')
        if not stack_id.startswith(f'arn:aws:cloudformation:{self.identity.region}:{account}:stack/'):
            raise ValueError('the saved StackId differs from the account or region')
        outputs = ledger.mapping(saved.get('outputs', {}))
        self.identity = RemovalIdentity(self.identity.stack, self.identity.region, account, stack_id, deployment_id,
                                        str(outputs.get('InstanceId', '')), str(saved.get('data_volume_id', '')),
                                        str(saved.get('budget_name', '')))
        gate_path = self.directory / 'gate-deployment.json'
        if gate_path.exists() and remote.read_record(gate_path).get('deployment_id') != deployment_id:
            raise ValueError('The gate record differs from the verified deployment')
        _ = self._has_matching_journal()
        stack = self._stack()
        if not stack:
            try:
                named = ledger.rows(self.api.call('describe-stacks', '--stack-name', self.identity.stack, service='cloudformation'), 'Stacks')
            except AwsUnavailable as error:
                if 'ValidationError' not in str(error) or 'does not exist' not in str(error):
                    raise
                named = ()
            if named and named[0].get('StackId') != self.identity.stack_id:
                raise ValueError('the named stack has another StackId')
        if complete:
            if stack:
                raise ValueError('a completed removal record cannot authorize another stack deletion')
            return True
        # Refusals must leave up available to record missing deletion identities.
        # The foundation template has no ComputeEnabled output now; a record without it has no builder.
        foundation_without_volume = (outputs.get('ComputeEnabled', 'false') == 'false'
                                     and not outputs.get('InstanceId') and not outputs.get('DataVolumeId')
                                     and saved.get('data_volume_id', '') == '')
        for key in ('data_volume_id', 'budget_name'):
            if key == 'data_volume_id' and foundation_without_volume:
                continue
            value = saved.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f'missing saved {key}; run deploy.py up once to record it')
        scaler = ledger.mapping(saved.get('scaler_user', {}))
        for key in ('name', 'arn', 'user_id'):
            value = scaler.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f'missing saved scaler {key}; run deploy.py up once to record it')
        _ = self._device_identity()
        if stack:
            outputs = self._outputs(stack)
            if foundation_without_volume and (outputs.get('ComputeEnabled', 'false') != 'false'
                    or outputs.get('InstanceId') or outputs.get('DataVolumeId')):
                raise ValueError('the live foundation has compute resources absent from the deployment record')
            for key, value in (('InstanceId', self.identity.instance), ('DataVolumeId', self.identity.volume),
                               ('BudgetName', self.identity.budget)):
                if value and outputs.get(key, value) != value:
                    raise ValueError(f'the live {key} differs from the deployment record')
        return False

    def _has_matching_journal(self) -> bool:
        path = self.directory / 'down.json'
        if not path.exists():
            return False
        journal = remote.read_record(path)
        for key in ('account_id', 'region', 'stack_id', 'deployment_id'):
            if journal.get(key) != getattr(self.identity, key):
                raise ValueError('the removal journal differs from the current deployment identity')
        return True

    def remember(self) -> None:
        path = self.directory / 'down.json'
        if not path.exists():
            write_text_atomic(path, json.dumps(asdict(self.identity)) + '\n')

    def foundation(self) -> bool:
        stack = self._stack()
        if not stack:
            return False

        def deleted() -> bool:
            current = self._stack()
            if current.get('StackStatus') == 'DELETE_FAILED':
                raise AwsUnavailable(f"The foundation has status DELETE_FAILED. {current.get('StackStatusReason', '')}")
            return not current

        delete_gate_stack(self.api, stack, self.identity,
            self._stack, lambda: self._wait(deleted, 'foundation deletion did not finish'))
        print('removed: foundation stack, scaler user, policies, and Budget actions')
        return True

    def data_volume(self) -> bool:
        changed = False
        if self.identity.volume:
            reply: dict[str, object]
            try:
                reply = self.api.call('describe-volumes', '--volume-ids', self.identity.volume)
            except AwsUnavailable as error:
                if 'InvalidVolume.NotFound' not in str(error):
                    raise
                reply = {'Volumes': []}
            volumes = ledger.rows(reply, 'Volumes')
            if volumes:
                if len(volumes) != 1 or volumes[0].get('VolumeId') != self.identity.volume:
                    raise ValueError('the retained volume identity differs')
                tags = {ledger.text(tag, 'Key'): str(tag.get('Value', '')) for tag in ledger.rows(volumes[0], 'Tags')}
                if tags.get('DeploymentId') != self.identity.deployment_id:
                    raise ValueError('the retained volume lacks the saved deployment ownership tag')
                if volumes[0].get('State') != 'deleting':
                    if volumes[0].get('State') != 'available' or ledger.rows(volumes[0], 'Attachments'):
                        raise ValueError('the retained data volume is still attached')
                    _ = self.api.call('delete-volume', '--volume-id', self.identity.volume)
                def volume_absent() -> bool:
                    try:
                        return not ledger.rows(self.api.call('describe-volumes', '--volume-ids', self.identity.volume), 'Volumes')
                    except AwsUnavailable as error:
                        if 'InvalidVolume.NotFound' in str(error):
                            return True
                        raise
                self._wait(volume_absent, 'the data volume deletion did not finish')
                print('removed: data volume; the /home build cache is lost')
                changed = True
        return changed

    def retained(self) -> bool:
        if not self.identity.budget:
            raise ValueError('missing saved Budget identity; run deploy.py up once to record it')
        changed = self.data_volume()
        if self.identity.budget:
            account = self.identity.account_id
            try:
                budget = ledger.mapping(self.api.call('describe-budget', '--account-id', account,
                    '--budget-name', self.identity.budget, service='budgets').get('Budget'))
                if budget.get('BudgetName') != self.identity.budget:
                    raise ValueError('the live Budget name differs from the saved identity')
            except AwsUnavailable as error:
                if 'NotFoundException' not in str(error):
                    raise
            else:
                _ = self.api.call('delete-budget', '--account-id', account, '--budget-name', self.identity.budget, service='budgets')
                print('removed: retained Budget')
                changed = True
        return changed

    def local_state(self) -> bool:
        changed = False
        # Explicit names preserve charges, claims, and every ledger record.
        for path in (self.directory / 'up.json', self.directory / 'box-tools.json',
                     self.directory / 'box-shell.json', self.directory / 'scaler-key.json',
                     *(self.output / name for name in ('preflight.json', 'parameters.json', 'template.json', 'bootstrap.sh', 'remote.conf'))):
            if path.exists():
                path.unlink()
                changed = True
        book = ledger.CostLedger(self.directory)
        if book.path.exists():
            snapshot = book.read_account_evidence()
            if snapshot.observations and snapshot.observations[-1].state != 'terminated' or book.pending_compute_requests():
                now = int(self.clock())
                book.observe(ledger.InstanceObservation(now, 'terminated', 'confirmed target removal'), confirms_transition=True)
                for request in book.pending_compute_requests():
                    book.resolve_compute_request(request, ledger.ComputeResourcesAbsent(now))
        write_text_atomic(self.directory / 'down-complete.json', json.dumps(self.saved, sort_keys=True) + '\n')
        (self.directory / 'gate-deployment.json').unlink(missing_ok=True)
        (self.directory / 'down.json').unlink(missing_ok=True)
        (self.directory / 'deployment.json').unlink(missing_ok=True)
        return changed

    def regional_gates(self) -> bool:
        return remove_regional_gates(self.api, self.directory, self.image_removal, include_home=True)

    def gate_image(self) -> bool:
        outcome = remove_gate_images(self.api, self.directory, self.clock, self.image_removal)
        if isinstance(outcome, GateImageRemovalRefused):
            raise ValueError(outcome.reason)
        return outcome

    def _kept_image(self) -> None:
        path = self.directory / 'image.json'
        if path.exists():
            record = remote.read_record(path)
            try:
                name = saved_image_name(self.api, {**record, 'image': ledger.text(record, 'image_id')})
            except AwsUnavailable:
                name = ''
            label = name or 'unknown image name'
            print(f'down: image kept: {label} in {self.api.region}. The next up can use it.')

    def run(self) -> bool:
        stages = (('routing-off', self.routing), ('tailscale-device', self.devices), ('regional-gates', self.regional_gates), ('scaler-keys', self.scaler),
                  ('foundation', self.foundation), ('retained-resources', self.retained),
                  ('gate-image', self.gate_image), ('local-state', self.local_state))
        with ledger_writer(self.directory), control_lock(self.directory / 'up'), ExitStack() as locks:
            try:
                if self.verify():
                    _ = self.regional_gates()
                    _ = self.gate_image()
                    for name, action in stages:
                        print(f'{name}: present')
                    self._kept_image()
                    return True
            except (OSError, ValueError, AwsUnavailable, subprocess.SubprocessError) as error:
                print('identity: refused: ' + self.admin.redact(str(error)))
                return False
            for name, action in stages:
                try:
                    if name == 'tailscale-device':
                        # Keep claims and controller actions excluded throughout resource removal.
                        paths = box.builder_state_paths()
                        _ = locks.enter_context(mac_test.locked(paths.lock))
                        if box.running_claims(paths):
                            raise ValueError('AWS claims remain live; retry after their completion')
                    changed = action()
                    status = 'no device' if isinstance(changed, NeverJoined) else 'done' if changed else 'present'
                    print(f'{name}: ' + status)
                except (OSError, ValueError, AwsUnavailable, subprocess.SubprocessError) as error:
                    print(f'{name}: refused: ' + self.admin.redact(str(error)))
                    return False
        self._kept_image()
        return True


def stack_outputs(stack: dict[str, object]) -> tuple[dict[str, object], ...]:
    return ledger.rows(stack, 'Outputs') if 'Outputs' in stack else ()


def verified_gate_bucket(stack: dict[str, object], deployment: str) -> tuple[str, ...]:
    for output in stack_outputs(stack):
        if output.get('OutputKey') == 'GateBucket':
            bucket = ledger.text(output, 'OutputValue')
            if bucket != f'cloud-claude-gate-{deployment}':
                raise ValueError('The GateBucket differs from the saved deployment')
            return (bucket,)
    return ()


def empty_gate_bucket(api: AwsCli, bucket: str, *, deployment: str, account_id: str) -> None:
    target = ('--bucket', bucket, '--expected-bucket-owner', account_id)
    try:
        tags = api.call('get-bucket-tagging', *target, service='s3api')
    except AwsUnavailable as error:
        if 'NoSuchBucket' in str(error):
            return
        raise
    deployments = [row.get('Value') for row in ledger.rows(tags, 'TagSet') if row.get('Key') == 'GateDeployment']
    if deployments != [deployment]:
        raise ValueError('The live gate bucket tag differs from the saved deployment')
    while True:
        try:
            objects = api.call('list-objects-v2', *target, '--no-paginate',
                               '--max-keys', str(GATE_BUCKET_DELETE_BATCH_SIZE), service='s3api')
        except AwsUnavailable as error:
            if 'NoSuchBucket' in str(error):
                return
            raise
        batch = ledger.rows(objects, 'Contents')[:GATE_BUCKET_DELETE_BATCH_SIZE] if 'Contents' in objects else ()
        if not batch:
            return
        keys = [{'Key': ledger.text(row, 'Key')} for row in batch]
        removed = api.call('delete-objects', *target, '--delete',
                           json.dumps({'Objects': keys, 'Quiet': True}), service='s3api')
        if removed.get('Errors'):
            raise AwsUnavailable(f'The gate bucket {bucket} still contains objects')


def gate_bucket_not_empty(reason: str) -> bool:
    return 'BucketNotEmpty' in reason or 'bucket you tried to delete is not empty' in reason.lower()


def gate_bucket_delete_failed(api: AwsCli, stack_id: str) -> bool:
    events = api.call('describe-stack-events', '--stack-name', stack_id, service='cloudformation')
    for event in ledger.rows(events, 'StackEvents'):
        if (event.get('PhysicalResourceId') == stack_id and event.get('ResourceType') == 'AWS::CloudFormation::Stack'
                and event.get('ResourceStatus') == 'DELETE_IN_PROGRESS'):
            break
        if event.get('LogicalResourceId') == 'GateBucket':
            return (event.get('ResourceStatus') == 'DELETE_FAILED'
                    and gate_bucket_not_empty(str(event.get('ResourceStatusReason', ''))))
    return False


def delete_gate_stack(api: AwsCli, stack: dict[str, object], identity: RemovalIdentity,
                      read_stack: Callable[[], dict[str, object]], wait: Callable[[], None]) -> None:
    start_delete = stack.get('StackStatus') != 'DELETE_IN_PROGRESS'
    buckets = verified_gate_bucket(stack, identity.deployment_id) if start_delete else ()
    for retry in range(GATE_BUCKET_DELETE_RETRIES + 1):
        if start_delete:
            for bucket in buckets:
                empty_gate_bucket(api, bucket, deployment=identity.deployment_id, account_id=identity.account_id)
        try:
            if start_delete:
                _ = api.call('delete-stack', '--stack-name', identity.stack_id, service='cloudformation')
            wait()
            return
        except AwsUnavailable as error:
            not_empty = gate_bucket_not_empty(str(error))
            if retry == GATE_BUCKET_DELETE_RETRIES or not (not_empty or 'DELETE_FAILED' in str(error)):
                raise
            stack_id = ledger.text(stack, 'StackId')
            stack = read_stack()
            if not stack:
                return
            if stack.get('StackId') != stack_id:
                raise ValueError('The gate stack identity changed during deletion') from error
            buckets = verified_gate_bucket(stack, identity.deployment_id)
            if not buckets or not (not_empty or gate_bucket_delete_failed(api, stack_id)):
                raise
            start_delete = stack.get('StackStatus') != 'DELETE_IN_PROGRESS'


def delete_regional_stack(api: AwsCli, stack: str, *, timeout_s: float | None = None,
                          already_deleting: bool = False) -> None:
    if not already_deleting:
        _ = api.call('delete-stack', '--stack-name', stack, service='cloudformation')
    _ = api.call('wait', 'stack-delete-complete', '--stack-name', stack,
                 service='cloudformation', timeout_s=timeout_s)


def remove_regional_gates(api: AwsCli, directory: Path, approval: ImageRemovalList | None = None, *,
                          include_home: bool = False) -> bool:
    """Remove regional stacks before deleting their copied images."""
    from scripts.aws_target.config import gate_deployment
    manifest_path = directory / 'gate-deployment.json'
    manifest = gate_deployment(manifest_path, api.region) if manifest_path.exists() else {}
    stack_path = directory / 'regional-stacks.json'
    stacks = remote.read_record(stack_path) if stack_path.exists() else {}
    for row in ledger.rows(manifest, 'regions') if manifest else ():
        if row.get('stack'):
            stacks[ledger.text(row, 'region')] = row['stack']
    changed = bool(stacks)
    sweep_regions = dict.fromkeys([*conf.read_or_repository('cloud_gate').words('regions'), *stacks,
        *(ledger.text(row, 'region') for row in ledger.rows(manifest, 'regions'))]) if stacks or include_home and manifest else {}
    for region in sweep_regions:
        target = api.in_region(region)
        reply = target.call('describe-instances', '--filters',
            'Name=tag:GateDeployment,Values=' + ledger.text(manifest, 'deployment_id'),
            'Name=tag:Workload,Values=cloud-claude-gate',
            'Name=instance-state-name,Values=pending,running,stopping,stopped')
        instances = [ledger.text(instance, 'InstanceId') for group in ledger.rows(reply, 'Reservations')
                     for instance in ledger.rows(group, 'Instances')]
        if instances:
            _ = target.call('terminate-instances', '--instance-ids', *instances)
            _ = target.call('wait', 'instance-terminated', '--instance-ids', *instances)
    for region, name in list(stacks.items()):
        target = api.in_region(region)
        try:
            delete_regional_stack(target, str(name))
        except AwsUnavailable as error:
            if 'does not exist' not in str(error):
                raise
        del stacks[region]
        write_text_atomic(stack_path, json.dumps(stacks) + '\n')
    remember_deployed_cpu_images(directory, manifest, api.region)
    if manifest and len(ledger.rows(manifest, 'regions')) > 1:
        manifest['regions'] = ledger.rows(manifest, 'regions')[:1]
        write_text_atomic(manifest_path, json.dumps(manifest, sort_keys=True) + '\n')
    removed = remove_regional_images(api, directory, AllSavedImages(), approval)
    return changed or removed


def remember_deployed_cpu_images(directory: Path, manifest: dict[str, object], home: str) -> None:
    """Save the identities of deployed and registered CPU images."""
    path = directory / 'regional-images.json'
    saved = remote.read_record(path) if path.exists() else {}
    registration = directory / CPU_GATE_IMAGE_STATE
    registered = remote.read_record(registration) if registration.exists() else {}
    rows = ledger.rows(manifest, 'regions') if manifest else ()
    retained = [(ledger.text(row, 'region'), ledger.text(row, 'cpu_image')) for row in rows if row.get('cpu_image')]
    if registered.get('image'):
        retained.append((home, ledger.text(registered, 'image')))
    known = {(row.get('region'), row.get('image')) for value in saved.values()
             if (row := ledger.mapping(value)).get('image')}
    for region, image in dict.fromkeys(retained):
        if (region, image) not in known:
            row: dict[str, object] = {'region': region, 'image': image, 'cpu_gate': True}
            if region == home and registered.get('image') == image:
                row['release'] = registered.get('name', '')
            saved[f'{region}:{image}'] = row
    if any(key not in known for key in retained):
        write_text_atomic(path, json.dumps(saved, sort_keys=True) + '\n')


@dataclass(frozen=True)
class AllSavedImages:
    """Remove every recorded image and upload."""


@dataclass(frozen=True)
class SupersededCpuImages:
    keep: frozenset[tuple[str, str]]


@dataclass(frozen=True)
class HomeCpuImages:
    """Remove only CPU images and uploads in the home region."""


def remove_regional_images(api: AwsCli, directory: Path,
                           scope: AllSavedImages | SupersededCpuImages | HomeCpuImages,
                           approval: ImageRemovalList | None = None) -> bool:
    """Remove the images and snapshots in the selected scope."""
    if isinstance(scope, SupersededCpuImages) and (approval is None or not approval.supplied):
        return False
    image_path = directory / 'regional-images.json'
    images = remote.read_record(image_path) if image_path.exists() else {}
    approval = approval if approval is not None else ImageRemovalList()
    replacement_regions: set[str] = set()
    if isinstance(scope, SupersededCpuImages):
        replacement_regions = {region for region, _ in scope.keep}
    changed = False
    for identity in tuple(images):
        if identity not in images:
            continue
        row = ledger.mapping(images[identity])
        region = ledger.text(row, 'region')
        if isinstance(scope, HomeCpuImages):
            if row.get('cpu_gate') is not True:
                continue
            if region != api.region:
                name = saved_image_name(api.in_region(region), row)
                if approval.allows(name, region):
                    approval.report_kept(name, region, 'outside the home region')
                continue
        if isinstance(scope, SupersededCpuImages):
            if row.get('cpu_gate') is not True or region not in replacement_regions:
                continue
            if (region, str(row.get('image', ''))) in scope.keep:
                name = saved_image_name(api.in_region(region), row)
                approval.report_kept(name, region, 'current CPU gate image')
                continue
        changed = remove_saved_image(api.in_region(region), image_path, images, identity, scope, approval) or changed
    return changed


CPU_GATE_COPY_TAG = 'CpuGateCopyToken'
CPU_GATE_IMAGE_PREFIX = 'nixos-cpu-gate-'
CPU_GATE_IMAGE_REGION = 'us-east-2'
CPU_GATE_IMAGE_STATE = 'cpu-gate-image.json'
IMAGE_REMOVAL_OPTION = '--image-removal-list'


def cpu_upload_snapshots(api: AwsCli, name: str) -> tuple[dict[str, object], ...]:
    return ledger.rows(api.call('describe-snapshots', '--owner-ids', 'self',
                                '--filters', 'Name=description,Values=' + name), 'Snapshots')


def deregister_saved_image(api: AwsCli, image: str) -> None:
    try:
        _ = api.call('deregister-image', '--image-id', image)
    except AwsUnavailable as error:
        if 'InvalidAMIID.NotFound' not in str(error):
            raise


def delete_saved_snapshot(api: AwsCli, snapshot: str) -> None:
    try:
        _ = api.call('delete-snapshot', '--snapshot-id', snapshot)
    except AwsUnavailable as error:
        if 'InvalidSnapshot.NotFound' not in str(error):
            raise


def image_snapshots(images: tuple[dict[str, object], ...]) -> tuple[str, ...]:
    return tuple(ledger.text(ledger.mapping(mapping['Ebs']), 'SnapshotId')
                 for image in images if 'BlockDeviceMappings' in image
                 for mapping in ledger.rows(image, 'BlockDeviceMappings') if mapping.get('Ebs'))


def saved_image_name(api: AwsCli, row: Mapping[str, object]) -> str:
    """Read the recorded name or ask EC2 for the name of an older saved image."""
    name = recorded_image_name(row)
    if name:
        return name
    if not row.get('image'):
        return ''
    image = str(row['image'])
    try:
        matches = ledger.rows(api.call('describe-images', '--image-ids', image), 'Images')
    except AwsUnavailable as error:
        if 'InvalidAMIID.NotFound' not in str(error):
            raise
        return ''
    return str(matches[0].get('Name', '')) if len(matches) == 1 and matches[0].get('ImageId') == image else ''


def recorded_image_name(row: Mapping[str, object]) -> str:
    for key in ('name', 'release', 'upload'):
        name = row.get(key)
        if isinstance(name, str) and name:
            return name
    return ''


OLD_HANA_SNAPSHOTS = ('snap-02a33369a07a2130d', 'snap-0e3efd319db73cd38')


def remove_old_hana_snapshots(api: AwsCli, *, approve_destroy: bool) -> None:
    """List or delete the two snapshots from the former Hana build disks."""
    target = api.in_region('us-east-2')
    ids = ','.join(OLD_HANA_SNAPSHOTS)
    reply = target.call('describe-snapshots', '--owner-ids', 'self', '--filters', 'Name=snapshot-id,Values=' + ids)
    snapshots: dict[str, tuple[int, str]] = {}
    for row in ledger.rows(reply, 'Snapshots'):
        snapshot = ledger.text(row, 'SnapshotId')
        if snapshot not in OLD_HANA_SNAPSHOTS or snapshot in snapshots:
            raise AwsUnavailable('AWS returned an unexpected snapshot record')
        snapshots[snapshot] = (ledger.nonnegative_integer(row, 'VolumeSize'), ledger.text(row, 'StartTime'))

    reply = target.call('describe-images', '--include-deprecated', '--include-disabled', '--filters',
                        'Name=block-device-mapping.snapshot-id,Values=' + ids)
    images: dict[str, set[str]] = {snapshot: set() for snapshot in OLD_HANA_SNAPSHOTS}
    for row in ledger.rows(reply, 'Images'):
        used = images.keys() & set(image_snapshots((row,)))
        if not used:
            raise AwsUnavailable('AWS returned an image without a matching snapshot')
        image = ledger.text(row, 'ImageId')
        for snapshot in used:
            images[snapshot].add(image)

    print(f'Old Hana snapshots in {target.region}')
    for snapshot in OLD_HANA_SNAPSHOTS:
        details = 'absent'
        if snapshot in snapshots:
            size, started = snapshots[snapshot]
            details = f'{size} GiB  {started}'
        print(f"{snapshot}  {details}  Images {', '.join(sorted(images[snapshot])) or 'none'}")

    in_use = any(images.values())
    if not approve_destroy:
        if snapshots and not in_use:
            print('Run deploy.py remove-hana-snapshots --approve-destroy to delete these snapshots.')
        return
    if in_use:
        raise AwsUnavailable('An image uses an old Hana snapshot. Keep both snapshots.')
    for snapshot in OLD_HANA_SNAPSHOTS:
        if snapshot in snapshots:
            delete_saved_snapshot(target, snapshot)
            print(f'{snapshot}  deletion complete')


# The image table reads journals from the former Hana deployment.
CREATED_HANA_IMAGE_REMOVALS = 'created-hana-images'
APPROVED_HANA_IMAGE_REMOVALS = 'approved-hana-images'
CPU_IMAGE_REMOVAL_PENDING = 'removal_pending'


def remove_saved_image(target: AwsCli, path: Path, images: dict[str, object], identity: str,
                       scope: AllSavedImages | SupersededCpuImages | HomeCpuImages,
                       approval: ImageRemovalList) -> bool:
    row = ledger.mapping(images[identity])
    image = str(row.get('image', ''))
    aliases = [key for key, other in images.items() if key == identity or image
               and ledger.mapping(other).get('image') == image and ledger.mapping(other).get('region') == target.region]
    name = next((label for key in aliases if (label := recorded_image_name(ledger.mapping(images[key])))), '')
    if not name:
        name = saved_image_name(target, row)
    if not approval.allows(name, target.region):
        if name and not any(row.get(key) for key in ('name', 'release', 'upload')):
            row['name'] = name
            write_text_atomic(path, json.dumps(images, sort_keys=True) + '\n')
        return False
    row['name'] = name
    if 'snapshots' not in row:
        matches: tuple[dict[str, object], ...] = ()
        snapshots: tuple[str, ...] = ()
        if 'upload' in row:
            name = ledger.text(row, 'upload')
            matches = ledger.rows(target.call('describe-images', '--owners', 'self',
                                              '--filters', 'Name=name,Values=' + name), 'Images')
            snapshots = tuple(ledger.text(item, 'SnapshotId') for item in cpu_upload_snapshots(target, name))
            if 'submitted' in row:
                snapshots += (ledger.text(row, 'submitted'),)
        elif 'copy_token' in row:
            tagged = f'Name=tag:{CPU_GATE_COPY_TAG},Values=' + ledger.text(row, 'copy_token')
            if not image:
                matches = ledger.rows(target.call('describe-images', '--owners', 'self', '--filters', tagged), 'Images')
            snapshots = tuple(ledger.text(item, 'SnapshotId') for item in ledger.rows(
                target.call('describe-snapshots', '--owner-ids', 'self', '--filters', tagged), 'Snapshots'))
        if matches:
            if len(matches) != 1:
                raise ValueError('EC2 returned more than one image for a saved request')
            if matches[0].get('Name', name) != name:
                raise ValueError('EC2 returned another image name for a saved request')
            image = ledger.text(matches[0], 'ImageId')
            row['image'] = image
        if image and not matches:
            try:
                reply = target.call('describe-images', '--image-ids', image)
            except AwsUnavailable as error:
                if 'InvalidAMIID.NotFound' not in str(error):
                    raise
            else:
                matches = ledger.rows(reply, 'Images')
        row['snapshots'] = list(dict.fromkeys((*snapshots, *image_snapshots(matches))))
        write_text_atomic(path, json.dumps(images) + '\n')
    if isinstance(scope, SupersededCpuImages) and (target.region, image) in scope.keep:
        approval.report_kept(name, target.region, 'current CPU gate image')
        return False
    if image and row.get('cpu_gate') is True:
        row[CPU_IMAGE_REMOVAL_PENDING] = True
    write_text_atomic(path, json.dumps(images) + '\n')
    aliases = [key for key, other in images.items() if key == identity or image
               and ledger.mapping(other).get('image') == image and ledger.mapping(other).get('region') == target.region]
    snapshots_to_remove = dict.fromkeys(snapshot for key in aliases
        for snapshot in cast(list[str], ledger.mapping(images[key]).get('snapshots', [])))
    retained_snapshots = {snapshot for key, other in images.items() if key not in aliases
        and ledger.mapping(other).get('region') == target.region
        for snapshot in cast(list[str], ledger.mapping(other).get('snapshots', []))}
    if image and not row.get('deregistered'):
        deregister_saved_image(target, image)
        row['deregistered'] = True
        write_text_atomic(path, json.dumps(images) + '\n')
    for snapshot in snapshots_to_remove:
        if snapshot not in retained_snapshots:
            delete_saved_snapshot(target, snapshot)
    registration = path.with_name(CPU_GATE_IMAGE_STATE)
    if (image and row.get('cpu_gate') is True and registration.exists()
            and (target.region == CPU_GATE_IMAGE_REGION or isinstance(scope, HomeCpuImages))):
        if remote.read_record(registration).get('image') == image:
            registration.unlink()
    for key in aliases:
        del images[key]
    write_text_atomic(path, json.dumps(images) + '\n')
    return True


def cpu_snapshot_cost_name(region: str, release: str) -> str:
    return f'cpu-gate-snapshot:{region}:{release}'


def hana_snapshot_cost_name(region: str, release: str) -> str:
    return f'hana-snapshot:{region}:{release}'


IMAGE_SNAPSHOT_COST_LOCK = 'image-snapshot-costs.lock'


def _write_image_cost_inventory(book: ledger.CostLedger, previous: ledger.ResourceInventory | None,
                                resources: Mapping[str, Decimal], clock: Callable[[], float],
                                pause: Callable[[float], None], reason: str) -> None:
    now = clock()
    if previous is not None and previous.at == int(now):
        pause(previous.at + 1 - now)
        now = clock()
    book.record_inventory(ledger.ResourceInventory(int(now),
        tuple(ledger.PricedResource(name, price) for name, price in resources.items()), reason,
        builder_removed=previous.builder_removed if previous is not None else False))


def record_gate_shared_cost(directory: Path, clock: Callable[[], float], monthly: Decimal, *,
                            pause: Callable[[float], None]) -> None:
    """Save the shared cost while the snapshot costs cannot change."""
    book = ledger.CostLedger(directory)
    with ledger_writer(directory), exclusive(directory / IMAGE_SNAPSHOT_COST_LOCK):
        inventories = book.read_account_evidence().inventories
        previous = inventories[-1] if inventories else None
        resources = {item.name: item.usd_per_month for item in previous.resources} if previous is not None else {}
        resources['gate-shared'] = monthly
        _write_image_cost_inventory(book, previous, resources, clock, pause, 'gate deployment')


def record_cpu_snapshot_costs(directory: Path, clock: Callable[[], float], confirmed: Mapping[str, Decimal], *,
                              pause: Callable[[float], None] = time.sleep, legacy_image_removed: bool = False) -> None:
    """Keep confirmed snapshot prices and remove prices for deleted copies."""
    book = ledger.CostLedger(directory)
    if not book.path.exists():
        return
    with ledger_writer(directory), exclusive(directory / IMAGE_SNAPSHOT_COST_LOCK):
        inventories = book.read_account_evidence().inventories
        if not inventories:
            return
        previous = inventories[-1]
        path = directory / 'regional-images.json'
        saved = remote.read_record(path) if path.exists() else {}
        retained = {cpu_snapshot_cost_name(ledger.text(row, 'region'), ledger.text(row, 'release'))
                    for value in saved.values() if 'release' in (row := ledger.mapping(value))}
        original = {item.name: item.usd_per_month for item in previous.resources}
        resources = {name: price for name, price in original.items()
                     if (not name.startswith('cpu-gate-snapshot:') or name in retained)
                     and not (legacy_image_removed and name == 'gate-image')}
        resources.update(confirmed)
        if resources != original:
            reason = 'gate image removed' if legacy_image_removed else 'gate deployment'
            _write_image_cost_inventory(book, previous, resources, clock, pause, reason)


def _gate_image_folder_identity(folder: Path) -> tuple[int, int]:
    from stat import S_ISDIR

    if folder.parent.resolve() != folder.parent:
        raise ValueError('the state directory path must be canonical and contain no links')
    status = folder.lstat()
    if not S_ISDIR(status.st_mode):
        raise ValueError('gate-image must be a directory and cannot be a link')
    return status.st_dev, status.st_ino


@dataclass(frozen=True)
class GateImageRemovalRefused:
    reason: str


def remove_gate_images(api: AwsCli, directory: Path, clock: Callable[[], float],
                       approval: ImageRemovalList | None = None) -> bool | GateImageRemovalRefused:
    """Delete the saved gate images before their snapshots and drop their cost row."""
    folder = directory.absolute() / 'gate-image'
    try:
        original = _gate_image_folder_identity(folder)
    except FileNotFoundError:
        record_cpu_snapshot_costs(directory, clock, {})
        return False
    except (OSError, RuntimeError, ValueError) as error:
        print(f'kept for a manual removal list: {folder} (teardown, {error})')
        return GateImageRemovalRefused(str(error))
    from scripts.aws_target.gate_box import GATE_IMAGE_OWNER_TAG
    removed, retained = remove_owned_images(api, directory, GATE_IMAGE_OWNER_TAG,
                                            approval if approval is not None else ImageRemovalList())
    if retained or not removed:
        return removed
    record_cpu_snapshot_costs(directory, clock, {}, legacy_image_removed=True)
    try:
        if _gate_image_folder_identity(folder) != original:
            raise ValueError('the gate-image directory changed during teardown')
    except FileNotFoundError:
        return False
    except (OSError, RuntimeError, ValueError) as error:
        print(f'kept for a manual removal list: {folder} (teardown, {error})')
        return GateImageRemovalRefused(str(error))
    shutil.rmtree(folder)
    return True


def remove_builder_image(api: AwsCli, directory: Path, approval: ImageRemovalList) -> bool:
    """Delete the former builder's saved images before their snapshots, then its image record."""
    removed, retained = remove_owned_images(api, directory, box.IMAGE_OWNER_TAG, approval)
    record = directory / 'image.json'
    if record.exists() and not retained and removed:
        record.unlink()
        removed = True
    return removed


def remove_owned_images(api: AwsCli, directory: Path, owner_tag: str,
                        approval: ImageRemovalList) -> tuple[bool, bool]:
    """Remove named legacy images and keep their snapshot identities if removal stops."""
    path = directory / 'legacy-image-removals.json'
    saved = remote.read_record(path) if path.exists() else {}
    filters = json.dumps([{'Name': 'tag:' + owner_tag, 'Values': ['true']}])
    images = ledger.rows(api.call('describe-images', '--owners', 'self', '--filters', filters), 'Images')
    changed = False
    for image in images:
        image_id = ledger.text(image, 'ImageId')
        key = f'{api.region}:{owner_tag}:{image_id}'
        if key not in saved:
            saved[key] = {'region': api.region, 'image': image_id, 'name': image.get('Name', ''),
                          'image_owner_tag': owner_tag, 'snapshots': list(image_snapshots((image,)))}
            changed = True
    if changed:
        write_text_atomic(path, json.dumps(saved, sort_keys=True) + '\n')
    removed = False
    retained = False
    for key in tuple(saved):
        if key not in saved:
            continue
        row = ledger.mapping(saved[key])
        if row.get('image_owner_tag') != owner_tag or row.get('region') != api.region:
            continue
        if remove_saved_image(api, path, saved, key, AllSavedImages(), approval):
            removed = True
        else:
            retained = True
    return removed, retained

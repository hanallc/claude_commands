"""Give the cloud gate tests a fake AWS transport that a child process can import at low cost."""
from __future__ import annotations

from collections.abc import Sequence
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from typing import cast, override

from scripts.aws_target import gate_box, ledger, machines, s3_presign, style_tools
from scripts.aws_target.aws_target import AwsUnavailable
from scripts.aws_target.ledger_test_support import account_reply
from scripts.production.gate_routes import GateJobResult, GateRun


def fixture_request(now: float) -> dict[str, object]:
    return {'style_commits': {'style': 'b' * 40}, 'attempt': 'attempt', 'commit': 'commit', 'tree': 'tree', 'mode': 'gate',
            'origin': '/private/origin', 'modules': ['scripts/fixture/test_ok.py'],
            'expires': int(now) + 1200, 'module_time_limit_s': 1800, 'source_key': 'source/private.bundle'}


def fixture_deployment() -> dict[str, object]:
    return {'deployment_id': 'fixture', 'bucket': 'fixture-bucket', 'revision': 'fixture-revision',
            'gpu_instance_types': list(machines.listed('gpu', list_name='test_machines')),
            'regions': [{'region': 'fixture-region', 'template': 'fixture-template', 'version': '1',
                'security_group': 'fixture-group',
                'subnets': [{'id': 'fixture-a', 'zone': 'a'}, {'id': 'fixture-b', 'zone': 'b'}]}]}


def fixture_result(now: float, status: int = 0, *, commit: str = 'commit', tree: str = 'tree') -> dict[str, object]:
    run = GateRun((GateJobResult('fixture', 'test_ok.py', status, 1, 'OK'),), 1, 2)
    record = gate_box.completion_record(run, 'attempt', commit, tree, 'fixture-guest', now, now + 1, 'gate')
    return {'attempt': 'attempt', 'commit': commit, 'tree': tree, 'host': 'fixture-guest',
            'verdict': 'pass' if run.passed else 'fail', 'gate': gate_box.encode_run(run), 'record': record, 'gate_s': 1.0}


def fixture_pack(state: Path, commit: str = 'b' * 40, *, repo: Path | None = None) -> Path:
    """Give the fixture and its children the same pin and pack."""
    if repo is not None:
        config = repo / 'config/style_reader.conf'
        config.parent.mkdir(parents=True, exist_ok=True)
        _ = config.write_text(f'{style_tools.KEY}={commit}\n')
    pack = style_tools.path(state, commit)
    pack.parent.mkdir(parents=True, exist_ok=True)
    _ = pack.write_bytes(b'fixture style pack')
    return pack


class FakeGateAws:
    """Implement only the operations that a gate scaler can request."""
    def __init__(self) -> None:
        self.log: str = 'fixture cloud output\n'
        self.commands: list[list[str]] = []
        self.launches: list[dict[str, object]] = []
        self.refusals: list[str] = []
        self.result: dict[str, object] = {}
        self.has_result: bool = True
        self.boot_error: str = ''
        self.has_log: bool = True
        self.state: str = 'running'
        self.state_reason: dict[str, str] = {}
        self.has_instance: bool = True
        self.terminated: bool = False
        self.terminated_instances: set[str] = set()
        self.confirm_termination: bool = True
        self.upload_error: str = ''
        self.upload_timeout: bool = False
        self.launch_timeouts: int = 0
        self.launch_errors: list[subprocess.SubprocessError] = []
        self.launch_reply: dict[str, object] = {'Instances': [{'InstanceId': 'i-fixture'}]}
        self.describe_errors: list[AwsUnavailable | subprocess.TimeoutExpired] = []
        self.read_timeouts: list[str] = []
        self.billing_pages: list[dict[str, object]] = []
        self.spot_history: dict[str, list[dict[str, object]]] = {}

    def artifact_bodies(self) -> dict[str, str]:
        objects: dict[str, str] = {}
        if self.has_log:
            objects['gate.log'] = self.log
        if self.boot_error:
            objects['boot-error.json'] = json.dumps({'error': self.boot_error}, sort_keys=True) + '\n'
        if self.has_result:
            objects['result.json'] = json.dumps(self.result, sort_keys=True) + '\n'
        return objects

    def __call__(self, arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
        args = list(arguments)
        self.commands.append(args)
        index = args.index('--region') + 2
        service, operation = args[index:index + 2]
        if self.read_timeouts and operation == self.read_timeouts[0]:
            _ = self.read_timeouts.pop(0)
            raise subprocess.TimeoutExpired(f'aws s3api {operation}', 30)
        reply: dict[str, object] = {}
        error = ''
        if operation == 'get-cost-and-usage':
            reply = self.billing_pages.pop(0) if self.billing_pages else account_reply(arguments)
        elif operation == 'describe-spot-price-history':
            region = args[args.index('--region') + 1]
            if region in self.spot_history:
                reply = {'SpotPriceHistory': self.spot_history[region]}
            elif '--start-time' in args and '--instance-types' in args:
                types = args[args.index('--instance-types') + 1:args.index('--product-descriptions')]
                reply = {'SpotPriceHistory': [
                    {'InstanceType': size, 'AvailabilityZone': zone, 'SpotPrice': '0.20',
                     'Timestamp': args[args.index('--start-time') + 1]}
                    for size in types for zone in ('a', 'b', 'fixture-zone', region + 'a', region + 'b', region + 'c')]}
        elif operation == 'export-credentials':
            assert service == 'configure'
            reply = {'AccessKeyId': 'fixture-access', 'SecretAccessKey': 'fixture-secret', 'SessionToken': 'fixture-token'}
        elif operation == 'put-object':
            if self.upload_timeout:
                raise subprocess.TimeoutExpired('aws s3api put-object', 30)
            error = self.upload_error
        elif operation == 'run-instances':
            self.launches.append(ledger.mapping(cast(object, json.loads(args[args.index('--cli-input-json') + 1]))))
            if self.launch_timeouts:
                self.launch_timeouts -= 1
                raise subprocess.TimeoutExpired('aws run-instances', 1)
            if self.launch_errors:
                raise self.launch_errors.pop(0)
            error = self.refusals.pop(0) if self.refusals else ''
            reply = self.launch_reply
        elif operation == 'list-objects-v2':
            prefix = args[args.index('--prefix') + 1]
            contents = [{'Key': prefix + name, 'ETag': '"' + sha256(body.encode()).hexdigest() + '"'}
                        for name, body in self.artifact_bodies().items()]
            if contents:
                reply['Contents'] = contents
        elif operation == 'get-object':
            key_at = args.index('--key') + 1
            key, destination = args[key_at], Path(args[key_at + 1])
            objects = self.artifact_bodies()
            name = key.rsplit('/', 1)[-1]
            if name in objects:
                _ = destination.write_text(objects[name])
            else:
                error = 'NoSuchKey'
        elif operation == 'terminate-instances':
            self.terminated = True
            self.terminated_instances.update(args[args.index('--instance-ids') + 1:args.index('--output')])
        elif operation == 'describe-instances':
            if self.describe_errors:
                raise self.describe_errors.pop(0)
            instance_ids = args[args.index('--instance-ids') + 1:args.index('--output')] if '--instance-ids' in args else ['i-fixture']
            instances: list[dict[str, object]] = []
            for instance_id in instance_ids:
                state = 'terminated' if instance_id in self.terminated_instances and self.confirm_termination else self.state
                instance: dict[str, object] = {'InstanceId': instance_id, 'State': {'Name': state},
                                              'LaunchTime': '2026-01-15T00:00:00+00:00'}
                if self.state_reason:
                    instance['StateReason'] = self.state_reason
                instances.append(instance)
            reply = {'Reservations': [{'Instances': instances}] if self.has_instance else []}
        else:
            raise AssertionError((service, operation))
        return subprocess.CompletedProcess(args, int(bool(error)), json.dumps(reply), error)


class FixtureArtifacts(s3_presign.Reader):
    """Use the fixture event stream for S3 reads without issuing an AWS command."""

    def request(self, operation: str, bucket: str, *args: str) -> dict[str, object]:
        reply = self.api.execute(['https', '--profile', self.api.profile, '--region', self.api.region,
                                  's3api', operation, '--bucket', bucket, *args],
                                 capture_output=True, text=True, timeout=self.api.timeout_s, check=False)
        if reply.returncode:
            raise AwsUnavailable(reply.stderr)
        return ledger.mapping(cast(object, json.loads(reply.stdout or '{}')))

    @override
    def etags(self, bucket: str, prefix: str) -> dict[str, str]:
        listing = self.request('list-objects-v2', bucket, '--prefix', prefix)
        return {ledger.text(row, 'Key'): ledger.text(row, 'ETag') for row in ledger.rows(listing, 'Contents')} if listing else {}

    @override
    def download(self, bucket: str, key: str, path: Path, *, region: str = '') -> bool:
        try:
            _ = self.request('get-object', bucket, '--key', key, str(path))
            return True
        except AwsUnavailable as error:
            if 'NoSuchKey' in str(error):
                return False
            raise

"""Test offline GPU preparation with private files and fake build commands."""
from __future__ import annotations

import base64
from collections.abc import Callable, Generator, Mapping, Sequence
from concurrent.futures import ALL_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import chdir, contextmanager, ExitStack, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from io import BytesIO, StringIO
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import format_datetime
import fcntl
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.util import module_from_spec, spec_from_file_location
import tarfile
import json
import linecache
import os
from pathlib import Path
import shlex
import shutil
import signal
from random import Random
import re
import select
import subprocess
import sys
import tempfile
from threading import Barrier, current_thread, Event, Lock, main_thread, Thread
import time
import tokenize
import tomllib
from typing import BinaryIO, Literal, cast, final, override
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from scripts.aws_target import config as aws_config
from scripts.aws_target import gpu_trial_records
from scripts.aws_target import cloud_gate, deploy, gpu_size_trial as trial, hana_placement_adapter, ledger, machines, run_cost, s3_presign
from scripts.aws_target.test_machines import machine_entries
from scripts.aws_target.aws_target import AwsCli, AwsUnavailable, largest_gate_vcpus
from scripts.aws_target.controller_lock import control_lock
from scripts.aws_target.daily_limit import COUNTED_IN_DAILY_LIMIT, OUTSIDE_DAILY_LIMIT, DailyLimitScope, OutsideDailyLimit
from scripts.aws_target.quota_requests import GPU_SPOT_QUOTA
from scripts.aws_target.gate_box import BOX_CURL_RETRY
from scripts.aws_target.gate_pin import REGION_PIN, UNPINNED, Pinned, PinValue
from scripts.aws_target.ledger_test_support import (
    CostFixture, install_aws_fixture_settings, override_fixture_settings,
)
from scripts.build_hold import build_hold
from scripts.build_queue import admission_records, admission_wire, progress_profile, remote_use, step_estimator
from scripts.build_queue.admission_client import AdmissionHoldCheck
from scripts.build_queue.queue_place import RepositoryProgramRow
from scripts.buildlog import repository
from scripts.build_targets import build_targets, target_config
from scripts.lib import atomic_file, build_folders, conf, process_start
from scripts.lib.checkout_test_support import write_stdlib_tool
from scripts.lib.file_lock import LockResult, exclusive, exclusive_within
from scripts.lib.process_group import fixture_process_lifeline
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import admission_configuration_fixture, config_environment, write_config_fixture
from scripts.mac_test import claim_state
from scripts.production import gate
from scripts.production.gate_modules import GateRefused


HARDWARE = 'deviceType = PHYSICAL_DEVICE_TYPE_DISCRETE_GPU\ndeviceName = Fixture GPU\n'
SOFTWARE = 'deviceType = PHYSICAL_DEVICE_TYPE_CPU\ndeviceName = llvmpipe\n'
NEXTEST_PASSED = (
    '{"type":"suite","event":"started","test_count":1}\n'
    '{"type":"test","event":"started","name":"fixture::shader_variants$draws"}\n'
    '{"type":"test","event":"ok","name":"fixture::shader_variants$draws"}\n'
    '{"type":"suite","event":"ok","passed":1}\n'
)
NEXTEST_PLAN = '    Starting 1 test across 1 binary\n'
GPU_GROUP_FILTER = 'group(=gpu) | group(/^gpu-/)'


def fake_tool_path(name: str, *, path: str | None = None) -> str:
    _ = path
    return name


def install_gpu_route_fixture(root: Path, deployment: dict[str, object]) -> None:
    """Give the CLI private settings and saved AWS grants."""
    _ = write_config_fixture(conf.path('build_targets'),
        'targets=natedev\npinned_targets=hana-gpu\nkind.hana-gpu=ssh\n'
        + 'platform.hana-gpu=linux\nsettings.hana-gpu=cloud_gate.conf\n'
        + f'gpu_test_filter={GPU_GROUP_FILTER}\n')
    (root / 'aws').mkdir(parents=True)
    trial.write_json(root / 'aws/gate-deployment.json', deployment)


class LogReadProbe:
    """Record bounded reads from an in-memory log."""
    def __init__(self, payload: bytes) -> None:
        self.content: BytesIO = BytesIO(payload)
        self.read_sizes: list[int] = []
        self.offsets: list[int] = []

    def __enter__(self) -> LogReadProbe:
        return self

    def __exit__(self, _kind: object, _value: object, _traceback: object) -> None:
        self.content.close()

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        return self.content.seek(offset, whence)

    def read(self, size: int) -> bytes:
        self.read_sizes.append(size)
        self.offsets.append(self.content.tell())
        return self.content.read(size)


def write_fixture_closure(arguments: Sequence[str], *, stdout: BinaryIO,
                          **_options: object) -> subprocess.CompletedProcess[bytes]:
    if list(arguments[:2]) != ['nix-store', '--export']:
        raise AssertionError(f'Unexpected export command: {arguments}')
    _ = stdout.write(b'fixture closure.export')
    return subprocess.CompletedProcess(arguments, 0)


@final
class LiveGpuClaimTests(unittest.TestCase):
    def test_a_claim_keeps_its_slot_until_the_owner_ends_and_the_cleanup_has_proof(self) -> None:
        with (tempfile.TemporaryDirectory() as directory,
              mock.patch.dict(os.environ, {'CONF_DIR': directory, 'BUILD_TARGETS_STATE_DIR': directory})):
            root = Path(directory)
            _ = write_config_fixture(root / 'cloud_gate.conf')
            _ = write_config_fixture(root / 'build_targets.conf',
                'targets=hana-gpu\npinned_targets=hana-gpu\nenabled.hana-gpu=on\n')
            paths = claim_state.state_paths('hana-gpu')
            paths.directory.mkdir()
            owners: dict[int, process_start.ProcessStart] = {
                1: process_start.Started('start'), 2: process_start.Gone(), 3: process_start.Gone(),
                4: process_start.Gone(), 5: process_start.Unreadable('fixture read failed'),
            }
            claims: list[claim_state.HeldClaim] = []
            for pid in owners:
                claim = f'{pid:032x}'
                record: claim_state.RemoteJobClaim = {'claim_id': claim, 'episode': claim, 'attempt': claim,
                    'remote_host': 'fixture-host', 'submitting_session': '', 'pid': pid, 'proc_start': 'start',
                    'what': 'Hana GPU test', 'since': '', 'worktree': directory, 'cleanup_pending': pid in (3, 4, 5)}
                path = root / f'{pid}.json'
                path.touch()
                claims.append(claim_state.HeldClaim(claim_state.WHOLE_MAC, path, record))
            with (mock.patch.object(claim_state, 'read_claims', return_value=tuple(claims)),
                  mock.patch.object(process_start, 'process_start', side_effect=owners.__getitem__),
                  mock.patch.object(gpu_trial_records, 'assigned_gpu_cleanup_confirmed',
                                    side_effect=[True, False]) as cleanup,
                  claim_state.locked(paths.lock)):
                kept = gpu_trial_records.live_gpu_claims(paths)
            self.assertEqual(cleanup.call_args_list,
                             [mock.call(f'{pid:032x}', holder_ended=True) for pid in (3, 4)])
            self.assertEqual([claim.record['pid'] for claim in kept], [1, 4, 5])
            self.assertEqual([claim.path.exists() for claim in claims], [True, False, False, True, True])


@final
class GpuTrialTests(unittest.TestCase):
    root: Path = Path()
    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        install_aws_fixture_settings(self.root / 'config')
        override_fixture_settings(self.root / 'config/cloud_gate.conf',
            'test_machines=g4dn.2xlarge gpu 8, g6.2xlarge gpu 8')
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {**config_environment(self.root / 'config'),
                'HOME': str(self.root), 'XDG_STATE_HOME': str(self.root / 'state'),
                'BUILD_TARGETS_STATE_DIR': str(self.root / 'targets'),
                'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'})))

    def test_standard_spot_requires_gpu_exclusion_after_the_whole_package_union(self) -> None:
        _ = write_config_fixture(conf.path('build_targets'), f'gpu_test_filter={GPU_GROUP_FILTER}\n')
        exclusion = f'not ({GPU_GROUP_FILTER})'
        packages = '(package(=tui_pane) | package(=cargo-port))'
        for names in ('', ' & test(one)', ' & (test(one) | test(two))'):
            trial.require_standard_nextest_filter(('--workspace', '-E', f'{packages}{names} & {exclusion}'))
        for expression in (packages, f'package(=a) | package(=b) & {exclusion}', f'(all() | package(=b)) & {exclusion}'):
            with self.assertRaises(ValueError):
                trial.require_standard_nextest_filter(('--workspace', '-E', expression))

    def test_empty_package_list_result_needs_zero_test_evidence(self) -> None:
        args = ('--workspace', '-E', '(package(=a) | package(=b))', '--no-tests=warn')
        trial.check_nextest_pass('', '    Starting 0 tests across 2 binaries\n', args)
        with self.assertRaises(ValueError):
            trial.check_nextest_pass('', '', args)

    def test_limits_follow_live_configuration(self) -> None:
        before = trial.settings()
        self.assertEqual(before.limit_usd, conf.decimal(conf.read('cloud_gate').text('gpu_size_trial_limit_usd')))
        config = conf.path('cloud_gate')
        override_fixture_settings(config,
            'gpu_size_trial_limit_usd=4\ngpu_size_trial_lifetime_minutes=25\n'
            + 'test_machines=g6.2xlarge gpu 8\ncap.trial=1.00')
        after = trial.settings()
        source = conf.read('cloud_gate')
        self.assertEqual(after.lifetime_minutes, source.whole('gpu_size_trial_lifetime_minutes'))
        self.assertEqual(after.limit_usd, conf.decimal(source.text('gpu_size_trial_limit_usd')))
        self.assertEqual(after.spot_max_usd_per_hour, {'g6.2xlarge': Decimal('1.00')})
        self.assertNotEqual(before, after)

    def test_trial_refuses_bad_caps(self) -> None:
        for value in ('0', '11', 'NaN', 'bad'):
            with self.subTest(value=value):
                override_fixture_settings(conf.path('cloud_gate'), 'cap.trial=' + value)
                with self.assertRaisesRegex(ValueError, 'cap.trial'):
                    _ = trial.settings()

    def test_hardware_check_requires_at_least_one_hardware_adapter(self) -> None:
        cpu = {'type': 'PHYSICAL_DEVICE_TYPE_CPU', 'name': 'llvmpipe'}
        for kind in ('DISCRETE', 'INTEGRATED', 'VIRTUAL'):
            gpu = {'type': f'PHYSICAL_DEVICE_TYPE_{kind}_GPU', 'name': 'Fixture GPU'}
            payload = HARDWARE.replace('DISCRETE', kind)
            for text, adapters in ((payload, (gpu,)), (payload + SOFTWARE, (gpu, cpu)),
                                   (SOFTWARE + payload, (cpu, gpu))):
                with self.subTest(kind=kind, payload=text):
                    self.assertEqual(trial.hardware_vulkan(text), adapters)
        for payload in (SOFTWARE, '', 'deviceType = unknown'):
            with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, 'at least one hardware Vulkan adapter'):
                _ = trial.hardware_vulkan(payload)

    def test_generated_guest_executes_both_runs_and_publishes_results(self) -> None:
        folder = self.root / 'guest'
        folder.mkdir()
        source = self.root / 'guest-source'
        (source / '.config').mkdir(parents=True)
        _ = (source / '.config/nextest.toml').write_text('[profile.ci]\n')
        with tarfile.open(folder / 'source.tar', 'w') as archive:
            archive.add(source / '.config', arcname='.config')
        downloaded_archive = self.root / 'downloaded-archive'
        _ = downloaded_archive.write_bytes(b'fixture archive')
        trial.write_json(folder / 'request.json', {'commit': 'a' * 40})
        trial.write_json(folder / 'manifest.json', {'nextest': 'cargo-nextest fixture', 'sha256': {
            'source.tar': trial.digest(folder / 'source.tar'),
            'hana-tests.tar.zst': trial.digest(downloaded_archive)}})
        trial.write_json(folder / 'setup.json', {'boot': 2, 'import_start': 3, 'import_end': 4, 'reboot': 5})
        uploaded = self.root / 'uploaded'
        uploaded.mkdir()
        trial.write_json(folder / 'links.json', {'started': '1', 'archive': str(downloaded_archive),
            'instance_type': 'g6.xlarge', 'result-1': str(uploaded / 'result-1.tar.gz'),
            'result-2': str(uploaded / 'result-2.tar.gz'), 'finished': str(uploaded / 'finished.json'),
            'progress': str(uploaded / 'progress.json'), 'progress_seconds': '1'})
        tools = self.root / 'guest-tools'
        tools.mkdir()
        fake = '''import json, os, shutil, sys, tomllib
from pathlib import Path
name = Path(sys.argv[0]).name
args = sys.argv[1:]
if name == 'vulkaninfo':
    print('deviceType = PHYSICAL_DEVICE_TYPE_DISCRETE_GPU\\ndeviceName = Fixture GPU\\n'
          'deviceType = PHYSICAL_DEVICE_TYPE_CPU\\ndeviceName = llvmpipe')
elif name == 'curl':
    if '-T' in args:
        shutil.copyfile(args[args.index('-T') + 1], args[-1])
        if '--write-out' in args:
            print(args[args.index('--write-out') + 1].replace('%{http_code}', '200'), end='')
    else:
        index = args.index('-o')
        shutil.copyfile(args[index - 1], args[index + 1])
elif name == 'cargo':
    if '--version' in args:
        print('cargo-nextest fixture')
    else:
        assert args[:2] == ['nextest', 'run'], args
        assert Path(args[args.index('--extract-to') + 1]).is_dir(), 'The extraction directory must exist'
        target = Path(os.environ['CARGO_TARGET_DIR'])
        target.mkdir()
        artifact = target / 'fixture-build'
        artifact.write_bytes(b'fixture build output')
        os.link(artifact, target / 'hard-link')
        config = Path(args[args.index('--config-file') + 1])
        junit = Path(tomllib.loads(config.read_text())['profile']['ci']['junit']['path'])
        junit.write_text('<testsuites/>')
        samples = Path(os.environ['GPU_TRIAL_SAMPLES'])
        samples.mkdir()
        (samples / 'test.json').write_text(json.dumps({'binary': 'fixture', 'test': 'test',
            'status': 0, 'wall_s': 1, 'largest_process_peak_rss_kib': 1024}))
'''
        for name in ('cargo', 'vulkaninfo', 'curl'):
            write_stdlib_tool(tools / name, fake)
        guest = folder / 'guest.py'
        _ = guest.write_text(trial.guest_program().replace(
            "root = Path('/var/lib/gpu-size-trial')", 'root = Path(' + repr(str(folder)) + ')', 1))
        result = subprocess.run([sys.executable, str(guest)], capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
            env={**os.environ, 'PATH': str(tools) + os.pathsep + os.environ.get('PATH', ''),
                 'GPU_TRIAL_CARGO': str(tools / 'cargo')})
        self.assertEqual(result.returncode, 0, result.stderr)
        finished = gpu_trial_records.read_json(uploaded / 'finished.json')
        self.assertEqual(finished['status'], 'complete', finished)
        self.assertEqual(finished['nextest_archive_bytes'], downloaded_archive.stat().st_size)
        self.assertEqual(gpu_trial_records.read_json(uploaded / 'progress.json')['step'], 'runner start')
        for number in (1, 2):
            with tarfile.open(uploaded / f'result-{number}.tar.gz') as bundle:
                names = bundle.getnames()
                run = bundle.extractfile(f'machines/g6.xlarge/{number}/run.json')
                assert run is not None
                with run:
                    report = gpu_trial_records.mapping(cast(object, json.load(run)))
                self.assertEqual(report['cargo_target_bytes'], len(b'fixture build output'))
                self.assertEqual(report['nextest_archive_bytes'], downloaded_archive.stat().st_size)
                machine = bundle.extractfile('machines/g6.xlarge/machine.json')
                assert machine is not None
                with machine:
                    record = gpu_trial_records.mapping(cast(object, json.load(machine)))
                self.assertEqual(record['adapters'], [
                    {'type': 'PHYSICAL_DEVICE_TYPE_DISCRETE_GPU', 'name': 'Fixture GPU'},
                    {'type': 'PHYSICAL_DEVICE_TYPE_CPU', 'name': 'llvmpipe'}])
            self.assertIn('machines/g6.xlarge/vulkan.txt', names)
            self.assertIn(f'machines/g6.xlarge/{number}/samples/test.json', names)
            self.assertIn(f'machines/g6.xlarge/{number}/junit.xml', names)

    def test_generated_guest_runs_one_locked_hana_nextest_command(self) -> None:
        folder = self.root / 'guest'
        folder.mkdir()
        workspace = self.root / 'Cargo.toml'
        _ = workspace.write_text('[workspace]\n')
        workflow = self.root / 'ci.yml'
        _ = workflow.write_text('env:\n  HANA_NEXTEST_VERSION: "0.9.143"\n')
        nextest_config = self.root / 'nextest.toml'
        _ = nextest_config.write_text('[profile.ci]\ndefault-filter = "all()"\nfail-fast = false\njunit = { path = "existing.xml", store-failure-output = false, '
                                     + 'store-success-output = true }\n')
        with tarfile.open(folder / 'source.tar', 'w') as archive:
            archive.add(workspace, arcname='Cargo.toml')
            archive.add(workflow, arcname='.github/workflows/ci.yml')
            archive.add(nextest_config, arcname='.config/nextest.toml')
        arguments = ['--profile', 'ci', '--test', 'shader_variants', '-E', 'package(hana_mimesis_tools)']
        manifest: dict[str, object] = {'commit': 'a' * 40, 'tree': 'b' * 40, 'nextest': 'cargo-nextest 0.9.143',
                    'hana_nextest': {'arguments': arguments, 'instance_types': ['g6.2xlarge']},
                    'sha256': {'source.tar': trial.digest(folder / 'source.tar')}}
        trial.write_json(folder / 'manifest.json', manifest)
        trial.write_json(folder / 'setup.json', {'boot': 2, 'import_start': 3, 'import_end': 4, 'reboot': 5})
        finished = self.root / 'finished.json'
        progress = self.root / 'progress-uploads.jsonl'
        final_progress = self.root / 'final-progress-uploads.jsonl'
        sizes = self.root / 'sizes.json'
        child_ack = self.root / 'stderr-child-ack'
        links = {'started': '1', 'attempt': 'fixture-attempt', 'finished': str(finished), 'progress': str(progress),
                 'sizes': str(sizes)}
        tools = self.root / 'guest-tools'
        tools.mkdir()
        fake = r"""import os, sys

name = os.path.basename(sys.argv[0])
args = sys.argv[1:]
progress_mode = os.environ.get('FIXTURE_PROGRESS_MODE', '')
archive_mode = os.environ.get('FIXTURE_ARCHIVE_MODE')
finished_path = os.environ['FIXTURE_FINISHED']
ack_path = os.environ['FIXTURE_CHILD_ACK']
version = args == ['nextest', '--version']

if name == 'curl' or (name == 'cargo' and not version):
    import json, time
    from pathlib import Path

    uploaded_result = Path(finished_path)
    child_ack = Path(ack_path)

def copy_file(source, destination):
    import shutil

    shutil.copyfile(source, destination)

def report_test_start(at):
    import datetime, tomllib

    config = tomllib.loads(Path(args[args.index('--config-file') + 1]).read_text())
    profile = args[args.index('--profile') + 1] if '--profile' in args else 'default'
    junit = config['profile'][profile]['junit']
    if profile == 'ci':
        assert not junit['store-failure-output']
        assert junit['store-success-output']
    started = datetime.datetime.fromtimestamp(at, datetime.timezone.utc)
    if progress_mode == 'invalid JUnit time':
        started = datetime.datetime.fromtimestamp(1, datetime.timezone.utc)
    Path(junit['path']).write_text(f'<testsuites timestamp="{started.isoformat()}"/>')
    Path('test-start').write_text(str(started.timestamp()))

def wait_for_progress(step, message):
    log = Path(os.environ['FIXTURE_PROGRESS_LOG'])
    offset = log.stat().st_size
    (Path(os.environ['CARGO_TARGET_DIR']).parent / 'fixture-progress-request').touch()
    while True:
        with log.open('rb') as stream:
            stream.seek(offset)
            line = stream.readline()
        if line.endswith(b'\n'):
            record = json.loads(line)
            assert (record['step'], record['line']) == (step, message), record
            return record['at']
        time.sleep(0.02)

if name == 'vulkaninfo':
    assert not progress_mode.startswith('cpu '), 'The standard box must not probe Vulkan'
    print('deviceType = ' + os.environ['FIXTURE_VULKAN'])
elif name == 'curl':
    destination = args[-1]
    status = 200
    if destination == 'fixture-plan':
        print(json.dumps({'parts': ['fixture-part'] * 38, 'complete': 'fixture-complete', 'abort': 'fixture-abort'}))
    elif destination in ('fixture-part', 'fixture-abort'):
        with Path(os.environ['FIXTURE_ARCHIVE_LOG']).open('a') as log:
            print(destination, file=log)
        if destination == 'fixture-part':
            assert Path(args[args.index('-T') + 1]).stat().st_size == 128 * 1024**2
            sys.exit(7)
    elif '--head' in args:
        print('HTTP/1.1 200 OK')
        print('Content-Length:', Path(destination).stat().st_size)
        print()
    elif '-o' in args and '-T' not in args:
        source = Path(destination)
        assert int(args[args.index('--max-filesize') + 1]) == 15
        copy_file(source, args[args.index('-o') + 1])
    else:
        assert '-T' in args
        source = Path(args[args.index('-T') + 1])
        if source.name == 'sizes.json':
            assert uploaded_result.exists()
        if source.name == 'progress.json':
            record = json.loads(source.read_text())
            log_path = Path(os.environ['FIXTURE_FINAL_PROGRESS']) if uploaded_result.exists() else Path(args[-1])
            with log_path.open('a') as log:
                print(json.dumps(record), file=log)
            if progress_mode == 'fail':
                sys.exit(1)
            if record['line'] == 'Waiting for the test deadline':
                source.with_name('archive-progress-ready').touch()
                if archive_mode == 'test deadline':
                    sys.stdin.buffer.read(1)
                    sys.exit(28)
        elif source.name == 'hana-tests.tar.zst' and archive_mode == 'upload fails':
            sys.exit(22)
        elif source.name == 'hana-tests.tar.zst' and archive_mode == 'multipart':
            raise AssertionError('The large archive must not use the single PUT')
        elif source.name == 'hana-tests.tar.zst':
            report = json.loads(Path(os.environ['FIXTURE_ARCHIVE_REPORT']).read_text())['nextest']['archive']
            assert report['archive_bytes'] == source.stat().st_size and report['archive_minutes'] > 0
            if archive_mode == 'redirect':
                status = 302
            elif archive_mode == 'size mismatch':
                Path(destination).write_bytes(b'truncated')
            else:
                copy_file(source, destination)
        else:
            copy_file(source, args[-1])
            if source.name == 'finished.json':
                if progress_mode == 'lingering stderr':
                    while not child_ack.exists():
                        time.sleep(.01)
    if '--write-out' in args:
        template = args[args.index('--write-out') + 1]
        print(template.replace('%{response_code}', str(status)).replace('%{http_code}', str(status)), end='')
elif name == 'cargo':
    if version:
        print(os.environ['FIXTURE_NEXTEST_VERSION'])
    else:
        if args[:2] == ['nextest', 'run']:
            import signal, subprocess

        assert 'CARGO_BUILD_JOBS' not in os.environ
        target = Path(os.environ['CARGO_TARGET_DIR'])
        with (target.parent / 'cargo-invocations').open('a') as log:
            print(json.dumps(args), file=log)
        assert Path('Cargo.toml').is_file()
        if args[:2] == ['nextest', 'run'] and '--archive-file' in args:
            assert not target.exists()
            assert Path.cwd() == target.parent / 'source'
            assert Path(args[args.index('--archive-file') + 1]).read_bytes() == b'fixture archive'
            assert os.environ['FIXTURE_TEST_SETTING'] == 'enabled'
            assert os.environ['WGPU_BACKEND'] == 'vulkan'
            target.mkdir()
            if archive_mode in ('test group deadline', 'discovery deadline'):
                child = subprocess.Popen([sys.executable, '-c',
                    'import fcntl, signal, sys; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                    'control = open(sys.argv[2], "rb"); '
                    'lock = open(sys.argv[1], "a"); fcntl.flock(lock, fcntl.LOCK_EX); '
                    'print("ready", flush=True); control.read(1)', str(target.parent / 'archive-child.lock'),
                    os.environ['FIXTURE_ARCHIVE_LIFELINE']],
                    process_group=0 if archive_mode == 'test group deadline' else None,
                    stdout=subprocess.PIPE, text=True)
                assert child.stdout.readline() == 'ready\n'
                child.stdout.close()
                (target.parent / 'archive-test-pid').write_text(str(child.pid))
            if archive_mode == 'test group deadline':
                def kill_test(signum, frame):
                    child.kill()
                    child.wait()
                    sys.exit(1)

                def stop_test(signum, frame):
                    child.terminate()
                    signal.signal(signal.SIGTERM, kill_test)
                    (target.parent / 'archive-first-term').touch()

                signal.signal(signal.SIGTERM, stop_test)
            if archive_mode == 'discovery deadline':
                def stop_discovery_parent(signum, frame):
                    (target.parent / 'archive-discovery-term').write_text('SIGTERM\n')
                    sys.exit(1)

                signal.signal(signal.SIGTERM, stop_discovery_parent)
            if archive_mode and archive_mode.endswith(' deadline'):
                with open(os.environ['FIXTURE_ARCHIVE_LIFELINE'], 'rb') as control:
                    (target.parent / 'archive-nextest-pid').write_text(str(os.getpid()))
                    print('Waiting for the test deadline', file=sys.stderr, flush=True)
                    (target.parent / 'fixture-progress-request').touch()
                    control.read(1)
            print(os.environ['FIXTURE_NEXTEST_PLAN'], end='', file=sys.stderr)
            if archive_mode == 'test counts':
                retry, final = os.environ['FIXTURE_COUNT_LINES'].splitlines()
                print(retry, file=sys.stderr, flush=True)
                wait_for_progress('test start', retry)
                print(final, file=sys.stderr)
            print(os.environ['FIXTURE_NEXTEST_PASSED'], end='')
            sys.exit(0)
        assert target.is_dir() and not list(target.iterdir())
        (target / 'fixture-build').write_bytes(b'fixture build output')
        assert os.environ['CARGO_NET_OFFLINE'] == 'true'
        if args[:2] == ['nextest', 'archive']:
            if archive_mode == 'build fails':
                print('could not compile fixture', file=sys.stderr)
                sys.exit(101)
            with Path(args[args.index('--archive-file') + 1]).open('wb') as archive:
                if archive_mode == 'multipart':
                    archive.truncate(5_000_000_001)
                else:
                    archive.write(b'fixture archive')
            if archive_mode == 'slow progress':
                compile_line = os.environ['FIXTURE_COMPILE_LINE']
                print(compile_line, file=sys.stderr, flush=True)
                wait_for_progress('build start', compile_line)
            sys.exit(0)
        if progress_mode in ('cpu pass', 'cpu incomplete'):
            assert os.environ['HANA_FIXTURE_ENV'] == 'test value'
            print(os.environ['FIXTURE_NEXTEST_PLAN'], end='', file=sys.stderr)
            if progress_mode == 'cpu pass':
                print(os.environ['FIXTURE_NEXTEST_PASSED'], end='')
            sys.exit(0)
        if progress_mode in ('empty package', 'empty target'):
            policy = 'warn' if '--no-tests=warn' in args else args[args.index('--no-tests') + 1]
            print('warning: no tests to run', file=sys.stderr)
            sys.exit(0 if policy == 'warn' else 4)
        if progress_mode == 'final count':
            print(os.environ['FIXTURE_NEXTEST_PLAN'], end='', file=sys.stderr)
            print(os.environ['FIXTURE_COUNT_LINES'], file=sys.stderr)
            print(os.environ['FIXTURE_NEXTEST_PASSED'], end='')
            sys.exit(0)
        if progress_mode in ('short test', 'invalid JUnit time', 'lingering stderr'):
            started = int(os.environ['FIXTURE_TEST_START'])
            report_test_start(started)
            print(os.environ['FIXTURE_NEXTEST_PLAN'], end='', file=sys.stderr, flush=True)
            if progress_mode == 'lingering stderr':
                _ = subprocess.Popen([sys.executable, '-c', '''
from pathlib import Path
import os, sys, time
while True:
    if Path(sys.argv[1]).exists():
        Path(sys.argv[2]).touch()
        break
    try:
        os.kill(int(sys.argv[3]), 0)
    except ProcessLookupError:
        break
    time.sleep(.01)
''', str(uploaded_result), str(child_ack), str(os.getppid())], stdin=subprocess.DEVNULL)
            Path('test-end').write_text(str(started + 1))
            print(os.environ['FIXTURE_NEXTEST_PASSED'], end='')
            sys.exit(0)
        if progress_mode in ('record', 'split start', 'test count', 'retry count'):
            compile_line = os.environ['FIXTURE_COMPILE_LINE']
            print(compile_line, file=sys.stderr, flush=True)
            plan = os.environ['FIXTURE_NEXTEST_PLAN']
            report_test_start(wait_for_progress('build start', compile_line))
            if progress_mode == 'split start':
                first, rest = plan.split(' across', 1)
                print(first, end='', file=sys.stderr, flush=True)
                wait_for_progress('build start', first.strip())
                burst = os.environ['FIXTURE_STDERR_BURST']
                print(' across' + rest + burst, end='', file=sys.stderr, flush=True)
                wait_for_progress('test start', burst.splitlines()[-1])
            else:
                print(plan, end='', file=sys.stderr, flush=True)
                wait_for_progress('test start', plan.strip())
            if progress_mode in ('test count', 'retry count'):
                for counted in os.environ['FIXTURE_COUNT_LINES'].splitlines():
                    print(counted, file=sys.stderr, flush=True)
                    wait_for_progress('test start', counted)
                slow = os.environ['FIXTURE_SLOW_LINE']
                print(slow, file=sys.stderr, flush=True)
                wait_for_progress('test start', slow)
            print(os.environ['FIXTURE_NEXTEST_PASSED'], end='')
            sys.exit(0)
        print('fixture stdout')
        print('fixture stderr', file=sys.stderr)
        sys.exit(100)
"""
        for name in ('cargo', 'vulkaninfo', 'curl'):
            write_stdlib_tool(tools / name, fake)
        guest = folder / 'guest.py'
        meminfo = folder / 'meminfo'
        _ = meminfo.write_text('MemTotal: 8388608 kB\nMemAvailable: 1048576 kB\n')
        fixture_driver = '''
archive_mode = os.environ.get('FIXTURE_ARCHIVE_MODE', '')
progress_mode = os.environ.get('FIXTURE_PROGRESS_MODE', '')
deadline_case = archive_mode.endswith(' deadline')
short_test = progress_mode in ('short test', 'invalid JUnit time', 'lingering stderr')
measured_exit = archive_mode and not deadline_case and archive_mode not in ('slow progress', 'test counts')
real_sleep = time.sleep
nextest_waiting = Event()
deadline_reached = Event()
reporter_finished = Event()
progress_request = root / 'fixture-progress-request'

class FixtureClock:
    elapsed = 0 if archive_mode else int(os.environ['FIXTURE_TEST_START']) - 1

    def monotonic(self):
        return self.elapsed

    time = monotonic

time = FixtureClock()

def wait_for_tick(interval, stopped):
    # Cargo asks for a progress tick after it writes the next frame.
    while not stopped():
        if progress_request.exists():
            progress_request.unlink()
            time.elapsed += interval
            return False
        real_sleep(0.01)
    return True

class FixtureFinished(Event):
    def set(self):
        super().set()
        reporter_finished.set()

    def wait(self, timeout=None):
        if deadline_case:
            nextest_waiting.wait()
        return wait_for_tick(timeout, self.is_set)

Event = FixtureFinished

class FixtureFuture:
    def __init__(self, future):
        self.future = future
        self.done = future.done

    def result(self, timeout=None):
        if not wait_for_tick(timeout, self.done):
            raise TimeoutError
        return self.future.result()

class FixtureExecutor(ThreadPoolExecutor):
    def submit(self, *args, **kwargs):
        return FixtureFuture(super().submit(*args, **kwargs))

ThreadPoolExecutor = FixtureExecutor

class FixtureProcess(subprocess.Popen):
    wait_count = 0
    cargo_finished = False

    def __init__(self, args, *options, **kwargs):
        self.started = time.monotonic()
        self.scan = args[1:] == [__file__, '--measure-output-sizes']
        self.payload = Path(args[args.index('-T') + 1]) if '-T' in args else None
        self.progress = self.payload is not None and self.payload.name == 'progress.json'
        if (self.scan and progress_mode == 'slow sizes') or (self.progress and archive_mode == 'test deadline'):
            # Hold the child until the guest kills it or communicate closes stdin.
            kwargs['stdin'] = subprocess.PIPE
        super().__init__(args, *options, **kwargs)

    def reach(self, marker):
        while not (root / marker).exists():
            assert self.poll() is None, f'The fixture exited before {marker}'
            real_sleep(0.01)

    def expire_after(self, marker, timeout):
        expires = time.monotonic() + timeout
        nextest_waiting.set()
        self.reach(marker)
        time.elapsed = max(time.elapsed, expires)
        deadline_reached.set()
        raise subprocess.TimeoutExpired(self.args, timeout)

    def communicate(self, input=None, timeout=None):
        if self.scan and progress_mode == 'slow sizes':
            assert timeout == 3, f'Expected a 3-second size scan timeout, got {timeout}'
            self.reach('fixture-scan-ready')
            time.elapsed += timeout
            raise subprocess.TimeoutExpired(self.args, timeout)
        if timeout is not None and archive_mode == 'checksum deadline' and self.args[:2] == [sys.executable, '-c']:
            self.expire_after('archive-checksum-pid', timeout)
        if self.progress:
            line = read_json(self.payload)['line']
            if (archive_mode == 'test deadline' and line == 'Waiting for the test deadline'
                    and timeout is not None):
                self.reach('archive-progress-ready')
                deadline_reached.wait()
                time.elapsed = max(time.elapsed, self.started + timeout)
                (root / 'fixture-progress-timeout').write_text(f'{self.started} {timeout}')
                raise subprocess.TimeoutExpired(self.args, timeout)
            if archive_mode == 'slow progress' and line == os.environ['FIXTURE_COMPILE_LINE']:
                result = super().communicate(input)
                reporter_finished.wait()
                time.elapsed += 4
                return result
        result = super().communicate(input)
        if '--max-filesize' in self.args:
            time.elapsed += 1
        if self.payload is not None and self.payload.name == 'hana-tests.tar.zst':
            time.elapsed += 1
        if deadline_case and self.payload is not None and self.payload.name == 'finished.json':
            time.elapsed += 1
            (root / 'fixture-result-uploaded-at').write_text(str(time.time()))
        return result

    def wait(self, timeout=None):
        if deadline_case and timeout is not None and self.args[1:3] == ['nextest', 'run']:
            self.wait_count += 1
            if self.wait_count == 1:
                self.expire_after('archive-progress-ready', timeout)
            if self.wait_count == 2 and archive_mode == 'test group deadline':
                self.expire_after('archive-first-term', timeout)
        status = super().wait()
        if not self.cargo_finished and self.args[0] == os.environ['GPU_TRIAL_CARGO']:
            self.cargo_finished = True
            if short_test and self.args[1:3] == ['nextest', 'run']:
                time.elapsed = float((root / 'source' / 'test-end').read_text())
            if measured_exit and self.args[1:3] in (['nextest', 'run'], ['nextest', 'archive']):
                time.elapsed += 1
        return status

subprocess.Popen = FixtureProcess
'''

        def guest_fixture(*, require_hardware_vulkan: bool = True) -> str:
            generated = trial.guest_program(require_hardware_vulkan=require_hardware_vulkan).replace(
                "root = Path('/var/lib/gpu-size-trial')", 'root = Path(' + repr(str(folder)) + ')', 1)
            generated = generated.replace("Path('/proc/meminfo')", f'Path({str(meminfo)!r})', 1)
            generated = generated.replace('\nos.chdir(root)\n', fixture_driver + '\nos.chdir(root)\n', 1)
            return generated.replace("if sys.argv[1:] == ['--measure-output-sizes']:\n",
                "if sys.argv[1:] == ['--measure-output-sizes']:\n"
                + "    assert Path(os.environ['FIXTURE_FINISHED']).exists()\n"
                + "    if os.environ.get('FIXTURE_PROGRESS_MODE') == 'slow sizes':\n"
                + "        (root / 'fixture-scan-ready').touch()\n"
                + "        sys.stdin.buffer.read(1)\n", 1)

        generated = guest_fixture()
        standard_guest = guest_fixture(require_hardware_vulkan=False)
        _ = guest.write_text(generated)
        compile_line = 'Compiling fixture v0.1.0'
        test_line = 'Running the fixture test'
        counted = 'PASS [   0.500s] (770/1395) fixture::shader_variants draws'
        retry_pass = 'TRY 2 PASS [   0.500s] (771/1395) fixture::shader_variants retries'
        retry_fail = 'TRY 3 FAIL [   0.500s] (772/1395) fixture::shader_variants fails'
        slow = 'SLOW [   5.000s] fixture::shader_variants loads'
        stderr_burst = 'Fixture test output\n' * 250 + test_line + '\n'
        environment = {**os.environ, 'PATH': str(tools) + os.pathsep + os.environ.get('PATH', ''),
                       'GPU_TRIAL_CARGO': str(tools / 'cargo'), 'CARGO_BUILD_JOBS': '8',
                       'FIXTURE_COMPILE_LINE': compile_line,
                       'FIXTURE_PROGRESS_LOG': str(progress), 'FIXTURE_STDERR_BURST': stderr_burst,
                       'FIXTURE_FINAL_PROGRESS': str(final_progress),
                       'FIXTURE_FINISHED': str(finished), 'FIXTURE_CHILD_ACK': str(child_ack),
                       'FIXTURE_NEXTEST_PLAN': NEXTEST_PLAN, 'FIXTURE_NEXTEST_PASSED': NEXTEST_PASSED,
                       'FIXTURE_SLOW_LINE': slow, 'FIXTURE_TEST_START': '11'}
        hardware = 'PHYSICAL_DEVICE_TYPE_DISCRETE_GPU'
        for version, device, failure, progress_mode in (
                ('0.9.142', hardware, 'does not match the Hana CI pin', 'ordinary'),
                ('0.9.143', 'PHYSICAL_DEVICE_TYPE_CPU', 'hardware Vulkan adapter', 'ordinary'),
                ('0.9.143', hardware, '', 'ordinary'),
                ('0.9.143', hardware, '', 'record'),
                ('0.9.143', hardware, '', 'split start'),
                ('0.9.143', hardware, '', 'test count'),
                ('0.9.143', hardware, '', 'retry count'),
                ('0.9.143', hardware, '', 'final count'),
                ('0.9.143', hardware, '', 'short test'),
                ('0.9.143', hardware, '', 'invalid JUnit time'),
                ('0.9.143', hardware, '', 'lingering stderr'),
                ('0.9.143', hardware, '', 'slow sizes'),
                ('0.9.143', hardware, '', 'fail'),
                ('0.9.143', hardware, '', 'empty package'),
                ('0.9.143', hardware, '', 'empty target'),
                ('0.9.143', 'PHYSICAL_DEVICE_TYPE_CPU', '', 'cpu pass'),
                ('0.9.143', 'PHYSICAL_DEVICE_TYPE_CPU', '', 'cpu incomplete')):
            with self.subTest(version=version, device=device, progress=progress_mode):
                (folder / 'fixture-progress-request').unlink(missing_ok=True)
                finished.unlink(missing_ok=True)
                progress.unlink(missing_ok=True)
                final_progress.unlink(missing_ok=True)
                sizes.unlink(missing_ok=True)
                manifest['nextest'] = 'cargo-nextest ' + version
                selection = (['--workspace', '-E', 'package(hana_mimesis_tools)', '--no-tests=warn']
                             if progress_mode == 'empty package' else arguments)
                standard = progress_mode.startswith('cpu ')
                if standard:
                    selection = [*arguments[:-1], f'{arguments[-1]} & not ({GPU_GROUP_FILTER})']
                manifest['hana_nextest'] = ({'arguments': selection, 'instance_types': ['c7a.4xlarge'],
                    'gpu_test_mode': 'none', 'test_environment': {'HANA_FIXTURE_ENV': 'test value'}} if standard else
                    {'arguments': selection, 'instance_types': ['g6.2xlarge']})
                trial.write_json(folder / 'manifest.json', manifest)
                short_run = progress_mode in ('short test', 'invalid JUnit time', 'lingering stderr')
                trial.write_json(folder / 'links.json', {**links, 'progress_seconds': '1'})
                count_lines = (retry_pass, retry_fail) if progress_mode == 'retry count' else (counted,)
                if standard:
                    _ = guest.write_text(standard_guest)
                result = subprocess.run([sys.executable, str(guest)], capture_output=True, text=True,
                    timeout=TEST_HANG_GUARD_SECS,
                                        env={**environment, 'FIXTURE_VULKAN': device,
                                             'FIXTURE_PROGRESS_MODE': progress_mode,
                                             'FIXTURE_COUNT_LINES': '\n'.join(count_lines),
                                             'FIXTURE_NEXTEST_VERSION': ledger.text(manifest, 'nextest')})
                self.assertEqual(result.returncode, 0, result.stderr)
                document = gpu_trial_records.read_json(finished)
                if failure:
                    self.assertEqual(document['status'], 'incomplete')
                    self.assertIn(failure, str(document['reason']))
                    self.assertFalse((folder / 'cargo-invocations').exists())
                    shutil.rmtree(folder / 'source')
                    continue
                self.assertNotIn('cargo_target_bytes', document)
                if progress_mode == 'slow sizes':
                    self.assertTrue((folder / 'fixture-scan-ready').is_file())
                    self.assertFalse(sizes.exists())
                else:
                    size_report = gpu_trial_records.read_json(sizes)
                    self.assertEqual(size_report['cargo_target_bytes'], len(b'fixture build output'))
                    self.assertIsNone(size_report['nextest_archive_bytes'])
                if progress_mode == 'short test':
                    end_of_tests = float((folder / 'source' / 'test-end').read_text())
                    steps = gpu_trial_records.mapping(document['steps'])
                    self.assertEqual(steps['test start'], float((folder / 'source' / 'test-start').read_text()))
                    self.assertEqual((steps['launch'], steps['import']), (2, 3))
                    self.assertLess(cast(float, steps['build start']), cast(float, steps['test start']))
                    self.assertLess(cast(float, steps['test start']), end_of_tests)
                    self.assertGreaterEqual(cast(float, steps['end']), end_of_tests)
                    self.assertNotIn('"test start"', progress.read_text())
                if progress_mode == 'invalid JUnit time':
                    self.assertNotIn('test start', gpu_trial_records.mapping(document['steps']))
                if progress_mode == 'lingering stderr':
                    self.assertTrue(child_ack.exists())
                calls = folder / 'cargo-invocations'
                call, = calls.read_text().splitlines()
                shutil.rmtree(folder / 'source')
                shutil.rmtree(folder / 'target')
                calls.unlink()
                records_counts = progress_mode in ('test count', 'retry count')
                records_progress = progress_mode in ('record', 'split start') or records_counts
                if progress_mode == 'empty target':
                    with self.assertRaisesRegex(ValueError, 'Cargo nextest selected no tests'):
                        _ = trial.nextest_result(document, 'fixture-attempt', manifest)
                elif progress_mode == 'cpu incomplete':
                    with self.assertRaisesRegex(ValueError, 'does not confirm that all selected tests passed'):
                        _ = trial.nextest_result(document, 'fixture-attempt', manifest)
                else:
                    actual = trial.nextest_result(document, 'fixture-attempt', manifest)
                    if progress_mode == 'empty package':
                        expected = (0, '', 'warning: no tests to run\n')
                    elif progress_mode == 'final count':
                        expected = (0, NEXTEST_PASSED, NEXTEST_PLAN + counted + '\n')
                    elif progress_mode == 'cpu pass':
                        expected = (0, NEXTEST_PASSED, NEXTEST_PLAN)
                    elif records_progress:
                        extra_stderr = stderr_burst if progress_mode == 'split start' else ''
                        if records_counts:
                            extra_stderr = '\n'.join((*count_lines, slow)) + '\n'
                        expected = (0, NEXTEST_PASSED, compile_line + '\n' + NEXTEST_PLAN + extra_stderr)
                    elif short_run:
                        expected = (0, NEXTEST_PASSED, NEXTEST_PLAN)
                    else:
                        expected = (100, 'fixture stdout\n', 'fixture stderr\n')
                    self.assertEqual((actual.exit_code, actual.stdout, actual.stderr), expected)
                if records_progress or progress_mode in ('fail', 'final count'):
                    records = [gpu_trial_records.mapping(cast(object, json.loads(line))) for line in progress.read_text().splitlines()]
                    self.assertEqual([row['step'] for row in records[:2]], ['runner start', 'build start'])
                    if records_progress:
                        compiling = next(index for index, row in enumerate(records) if row['line'] == compile_line)
                        testing = next(index for index, row in enumerate(records) if row['step'] == 'test start')
                        self.assertLess(compiling, testing)
                        self.assertEqual(records[compiling]['step'], 'build start')
                        last_line = test_line if progress_mode == 'split start' else NEXTEST_PLAN.strip()
                        self.assertEqual(ledger.text(records[testing], 'line').strip(), last_line)
                        steps = gpu_trial_records.mapping(document['steps'])
                        self.assertGreaterEqual(cast(float, steps['build start']), ledger.instant(records[1], 'at'))
                        self.assertLessEqual(cast(float, steps['build start']), ledger.instant(records[compiling], 'at') + 1)
                        self.assertLessEqual(cast(float, steps['test start']), ledger.instant(records[testing], 'at') + 1)
                    if records_counts:
                        done_counts = (771, 772, 772) if progress_mode == 'retry count' else (770, 770)
                        for line, done in zip((*count_lines, slow), done_counts, strict=True):
                            row = next(record for record in records if record['line'] == line)
                            self.assertEqual((row['tests_done'], row['tests_total']), (done, 1395))
                            self.assertEqual(ledger.instant(row, 'ram_used_bytes'), 7_516_192_768)
                    if progress_mode == 'final count':
                        self.assertEqual([row['step'] for row in records], ['runner start', 'build start'])
                        final = gpu_trial_records.read_json(final_progress)
                        self.assertEqual((final['step'], final['line'], final['tests_done'], final['tests_total']),
                                         ('test start', counted, 770, 1395))
                if progress_mode == 'empty package':
                    self.assertIn('--no-tests=warn', gpu_trial_records.string_list(cast(object, json.loads(call))))
                else:
                    self.assertEqual(cast(object, json.loads(call)),
                                     ['nextest', 'run', '--locked', '--offline', '--target-dir', str(folder / 'target'),
                                      '--no-tests', 'fail', '--color', 'never', '--message-format', 'libtest-json',
                                      '--message-format-version', '0.1', '--config-file', str(folder / 'nextest.toml'), *selection])
        for size, require_vulkan, device in (
            ('g6.2xlarge', True, hardware),
            ('c7a.4xlarge', False, 'PHYSICAL_DEVICE_TYPE_CPU'),
        ):
            with self.subTest(cargo_type=size):
                finished.unlink()
                cargo_manifest: dict[str, object] = {**manifest, 'hana_nextest': trial.HanaGpuRequest(
                    ('--workspace', '--', '-D', 'warnings'), (size,), step=trial.CargoStep('clippy')).fields()}
                trial.write_json(folder / 'manifest.json', cargo_manifest)
                _ = guest.write_text(generated if require_vulkan else standard_guest)
                result = subprocess.run([sys.executable, str(guest)], capture_output=True, text=True,
                                        timeout=TEST_HANG_GUARD_SECS, env={**environment, 'FIXTURE_VULKAN': device,
                                            'FIXTURE_NEXTEST_VERSION': 'cargo-nextest 0.9.143'})
                self.assertEqual(result.returncode, 0, result.stderr)
                actual = trial.nextest_result(gpu_trial_records.read_json(finished), 'fixture-attempt', cargo_manifest)
                self.assertEqual(actual.exit_code, 100)
                calls = folder / 'cargo-invocations'
                call, = calls.read_text().splitlines()
                self.assertEqual(cast(object, json.loads(call)),
                    ['clippy', '--locked', '--offline', '--color', 'never', '--workspace', '--', '-D', 'warnings'])
                shutil.rmtree(folder / 'source')
                shutil.rmtree(folder / 'target')
                calls.unlink()

        archive_manifest: dict[str, object] = {**manifest, 'trial': 'fixture-trial', 'hana_nextest':
            trial.HanaGpuRequest((), ('c7a.4xlarge',), step=trial.ArchiveStep()).fields()}
        trial.write_json(folder / 'manifest.json', archive_manifest)
        _ = guest.write_text(standard_guest)
        archive_path = folder / 'hana-tests.tar.zst'
        upload = self.root / 'uploaded-archive'
        report = self.root / 'published-archive-build.json'
        archive_log = self.root / 'archive-requests'
        archive_attempt = 'c' * 64
        key = f'requests/gpu-size-trial/fixture-trial/{archive_attempt}/hana-tests.tar.zst'
        links = gpu_trial_records.read_json(folder / 'links.json')
        for mode, code, error, byte_count in (
            ('single PUT', 0, '', 15),
            ('upload fails', 1, 'Upload the archive: curl exited with status 22', 15),
            ('multipart', 1, 'Upload archive part 1: curl exited with status 7', 5_000_000_001),
            ('build fails', 101, '', 0),
            ('redirect', 1, 'Upload the archive: unexpected HTTP status 302', 15),
            ('size mismatch', 1, 'The stored archive size differs from the local archive size', 15),
            ('slow progress', 0, '', 15),
        ):
            with self.subTest(archive=mode), ExitStack() as cleanup:
                calls = folder / 'cargo-invocations'
                _ = cleanup.callback(calls.unlink, missing_ok=True)
                _ = cleanup.callback(shutil.rmtree, folder / 'source', ignore_errors=True)
                _ = cleanup.callback(shutil.rmtree, folder / 'target', ignore_errors=True)
                _ = cleanup.callback((folder / 'fixture-progress-request').unlink, missing_ok=True)
                upload.unlink(missing_ok=True)
                report.unlink(missing_ok=True)
                progress.unlink(missing_ok=True)
                finished.unlink(missing_ok=True)
                archive_path.unlink(missing_ok=True)
                trial.write_json(folder / 'links.json', {**links, 'attempt': archive_attempt, 'archive_put': str(upload),
                    'archive_key': key, 'archive_bucket': 'fixture-bucket',
                    'archive_head': str(upload), 'archive_build': str(report),
                    'archive_region': 'fixture-region', 'archive_plan': 'fixture-plan', 'archive_plan_wait_seconds': '6',
                    'archive_stop_at': '20'})
                completed = subprocess.run([sys.executable, str(guest)], capture_output=True, text=True,
                    timeout=TEST_HANG_GUARD_SECS, env={**environment, 'FIXTURE_NEXTEST_VERSION': 'cargo-nextest 0.9.143',
                         'FIXTURE_ARCHIVE_MODE': mode, 'FIXTURE_ARCHIVE_LOG': str(archive_log),
                         'FIXTURE_ARCHIVE_REPORT': str(report)})
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertEqual(cast(object, json.loads(calls.read_text())), ['nextest', 'archive', '--workspace',
                    '--archive-file', str(archive_path), '--locked', '--offline', '--color', 'never'])
                document = gpu_trial_records.read_json(finished)
                actual = trial.nextest_result(document, archive_attempt, archive_manifest)
                self.assertEqual(actual.exit_code, code)
                if mode == 'build fails':
                    self.assertIn('could not compile fixture', actual.stderr)
                    self.assertNotIn('archive', gpu_trial_records.mapping(document['nextest']))
                else:
                    self.assertIsInstance(actual, trial.HanaArchiveResult)
                    assert isinstance(actual, trial.HanaArchiveResult)
                    self.assertEqual((actual.archive_bytes, actual.archive_s3_key, actual.archive_region,
                                      actual.archive_upload_error), (byte_count, key, 'fixture-region', error))
                    self.assertGreater(actual.archive_minutes, 0)
                    if mode == 'slow progress':
                        self.assertAlmostEqual(actual.archive_minutes * 60, 1)
                if mode in ('single PUT', 'slow progress'):
                    self.assertEqual(upload.read_bytes(), b'fixture archive')
                    assert isinstance(actual, trial.PublishedHanaArchiveResult)
                    self.assertEqual((actual.archive_bucket, actual.archive_sha256), ('fixture-bucket', trial.digest(upload)))
                    self.assertGreater(actual.archive_upload_minutes, 0)
                elif mode == 'size mismatch':
                    self.assertEqual(upload.read_bytes(), b'truncated')
                else:
                    self.assertFalse(upload.exists())
                if mode == 'multipart':
                    self.assertEqual(archive_log.read_text().splitlines(), ['fixture-part', 'fixture-abort'])

        published = trial.nextest_result(gpu_trial_records.read_json(finished), archive_attempt, archive_manifest)
        stored = trial.StoredHanaArchive.from_fields(asdict(published))
        run_manifest: dict[str, object] = {**manifest, 'hana_nextest': trial.HanaGpuRequest(
            ('--profile', 'ci', '-E', '(group(gpu) | group(gpu-render))'), ('g6.2xlarge',),
            step=trial.ArchiveRunStep(stored),
            test_environment=(('FIXTURE_TEST_SETTING', 'enabled'), ('CARGO_BUILD_JOBS', '3'))).fields()}
        trial.write_json(folder / 'manifest.json', run_manifest)
        _ = guest.write_text(generated)
        _ = (tools / 'sitecustomize.py').write_text('''import hashlib, os
from pathlib import Path

file_digest = hashlib.file_digest

def slow_archive_checksum(content, algorithm):
    archive = Path(os.environ['FIXTURE_ARCHIVE_PATH'])
    if archive.is_file() and os.path.samestat(archive.stat(), os.fstat(content.fileno())):
        with open(os.environ['FIXTURE_ARCHIVE_LIFELINE'], 'rb') as control:
            pid_file = archive.with_name('archive-checksum-pid')
            pending = pid_file.with_suffix('.tmp')
            pending.write_text(str(os.getpid()))
            pending.rename(pid_file)
            control.read(1)
    return file_digest(content, algorithm)

hashlib.file_digest = slow_archive_checksum
''')
        for mode, payload, code, reason in (
            ('verified download', b'fixture archive', 0, ''),
            ('test counts', b'fixture archive', 0, ''),
            ('truncated download', b'truncated', 1, 'wrong size'),
            ('bad checksum', b'fixture archive'.upper(), 1, 'wrong checksum'),
            ('test deadline', b'fixture archive', 124, 'The Hana archive run reached its test deadline'),
            ('checksum deadline', b'fixture archive', 1, 'The Hana archive checksum reached its deadline'),
            ('test group deadline', b'fixture archive', 124, 'The Hana archive run reached its test deadline'),
            ('discovery deadline', b'fixture archive', 124, 'The Hana archive run reached its test deadline'),
        ):
            with self.subTest(archive_run=mode), ExitStack() as cleanup:
                calls = folder / 'cargo-invocations'
                _ = cleanup.callback(calls.unlink, missing_ok=True)
                _ = cleanup.callback(shutil.rmtree, folder / 'source', ignore_errors=True)
                _ = cleanup.callback(shutil.rmtree, folder / 'target', ignore_errors=True)
                for marker in ('archive-progress-ready', 'archive-first-term', 'fixture-progress-request',
                               'fixture-progress-timeout', 'fixture-result-uploaded-at'):
                    _ = cleanup.callback((folder / marker).unlink, missing_ok=True)
                lifeline = folder / f'archive-child-lifeline-{mode}'
                cleanup.enter_context(fixture_process_lifeline(lifeline))
                progress.unlink(missing_ok=True)
                finished.unlink(missing_ok=True)
                final_progress.unlink(missing_ok=True)
                archive_path.unlink(missing_ok=True)
                _ = upload.write_bytes(payload)
                deadline_case = mode.endswith(' deadline')
                stop_at = 20
                trial.write_json(folder / 'links.json', {**links, 'archive_get': str(upload),
                    'archive_stop_at': str(stop_at), 'archive_storage_cost_usd': '0.0042'})
                slow_checksum = ({'PYTHONPATH': str(tools), 'FIXTURE_ARCHIVE_PATH': str(archive_path)}
                                 if mode == 'checksum deadline' else {})
                completed = subprocess.run([sys.executable, str(guest)], capture_output=True, text=True,
                    timeout=TEST_HANG_GUARD_SECS, env={**environment, **slow_checksum, 'FIXTURE_VULKAN': hardware,
                        'FIXTURE_NEXTEST_VERSION': 'cargo-nextest 0.9.143', 'FIXTURE_ARCHIVE_MODE': mode,
                        'FIXTURE_COUNT_LINES': '\n'.join((retry_pass, retry_fail)),
                        'FIXTURE_ARCHIVE_LIFELINE': str(lifeline)})
                self.assertEqual(completed.returncode, 0, completed.stderr)
                document = gpu_trial_records.read_json(finished)
                actual = trial.nextest_result(document, 'fixture-attempt', run_manifest)
                assert isinstance(actual, trial.HanaArchiveRunResult)
                self.assertEqual(actual.exit_code, code, actual.stderr)
                self.assertGreater(actual.download_minutes, 0)
                self.assertEqual(actual.storage_cost_usd, 0.0042)
                if reason:
                    self.assertIn(reason, actual.stderr)
                if deadline_case:
                    finished_at = stop_at - trial.ARCHIVE_RUN_RESULT_PREPARE_SECONDS
                    if mode == 'test group deadline':
                        finished_at += trial.ARCHIVE_RUN_SIGNAL_GRACE_SECONDS
                    self.assertEqual(document['finished'], finished_at)
                    uploaded_at = float((folder / 'fixture-result-uploaded-at').read_text())
                    self.assertGreater(uploaded_at, finished_at)
                    self.assertLess(uploaded_at, stop_at)
                if mode == 'checksum deadline':
                    with self.assertRaises(ProcessLookupError):
                        os.kill(int((folder / 'archive-checksum-pid').read_text()), 0)
                if mode == 'test deadline':
                    started_at, timeout = map(float, (folder / 'fixture-progress-timeout').read_text().split())
                    remaining = stop_at - trial.ARCHIVE_RUN_RESULT_PREPARE_SECONDS - started_at
                    self.assertGreater(timeout, 0)
                    self.assertLessEqual(timeout, remaining)
                if code == 1:
                    self.assertFalse(calls.exists())
                    self.assertEqual(actual.test_minutes, 0)
                else:
                    if mode == 'test counts':
                        self.assertEqual((actual.stdout, actual.stderr),
                                         (NEXTEST_PASSED, '\n'.join((NEXTEST_PLAN.rstrip(), retry_pass, retry_fail, ''))))
                        records = [gpu_trial_records.mapping(cast(object, json.loads(line)))
                                   for line in progress.read_text().splitlines()]
                        live = next(record for record in records if record['line'] == retry_pass)
                        final = gpu_trial_records.read_json(final_progress)
                        for sample, done in ((live, 771), (final, 772)):
                            self.assertEqual((sample['step'], sample['tests_done'], sample['tests_total']),
                                             ('test start', done, 1395))
                            self.assertEqual(ledger.instant(sample, 'ram_used_bytes'), 7_516_192_768)
                        self.assertEqual(final['line'], retry_fail)
                    elif code == 0:
                        self.assertEqual((actual.stdout, actual.stderr), (NEXTEST_PASSED, NEXTEST_PLAN))
                    else:
                        self.assertIn('Waiting for the test deadline', progress.read_text())
                        with self.assertRaises(ProcessLookupError):
                            os.kill(int((folder / 'archive-nextest-pid').read_text()), 0)
                    self.assertGreater(actual.test_minutes, 0)
                    self.assertEqual(cast(object, json.loads(calls.read_text())), [
                        'nextest', 'run', '--archive-file', str(archive_path),
                        '--workspace-remap', str(folder / 'source'), '--extract-to', str(folder), '--no-tests', 'fail',
                        '--color', 'never', '--message-format', 'libtest-json', '--message-format-version', '0.1',
                        '--profile', 'ci', '-E', '(group(gpu) | group(gpu-render))'])
                if mode == 'test group deadline':
                    pid = int((folder / 'archive-test-pid').read_text())
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
                if mode == 'discovery deadline':
                    self.assertEqual((folder / 'archive-discovery-term').read_text(), 'SIGTERM\n')
                    with exclusive_within(folder / 'archive-child.lock', TEST_HANG_GUARD_SECS) as status:
                        self.assertIs(status, LockResult.ACQUIRED, 'The discovery child still holds its lock')

    def test_hana_nextest_uses_cargo_default_jobs(self) -> None:
        cargo = self.root / 'cargo'
        _ = cargo.write_text('#!/bin/sh\nprintf "%s" "${CARGO_BUILD_JOBS+set=$CARGO_BUILD_JOBS}"\n')
        cargo.chmod(0o700)
        links: dict[str, object] = {'attempt': 'fixture-attempt', 'progress_seconds': '1'}
        for name, box, request in (
            ('box', {'CARGO_BUILD_JOBS': '8'}, {}),
            ('box-and-request', {'CARGO_BUILD_JOBS': '8'}, {'CARGO_BUILD_JOBS': '3'}),
        ):
            with self.subTest(name=name):
                folder = self.root / name
                folder.mkdir()
                manifest: dict[str, object] = {'commit': 'a' * 40, 'tree': 'b' * 40,
                    'hana_nextest': {'arguments': [], trial.HANA_TEST_ENVIRONMENT: request}}
                environment = {'GPU_TRIAL_CARGO': str(cargo), **box}
                result = trial.run_hana_nextest(folder, folder, manifest, links, environment, {},
                                                require_hardware_vulkan=False)
                self.assertEqual(result['exit_code'], 0)
                self.assertEqual(result['stdout'], '')

    def test_a_cargo_step_passes_on_its_exit_status_alone(self) -> None:
        cargo = trial.HanaGpuRequest(('--workspace',), ('g6.2xlarge',), step=trial.CargoStep('check'))
        self.assertEqual(trial.nextest_request({'hana_nextest': cargo.fields()}), cargo)
        document: dict[str, object] = {'status': 'complete', 'nextest': {
            'attempt': 'fixture-attempt', 'commit': 'a' * 40, 'tree': 'b' * 40, 'exit_code': 0, 'stdout': '', 'stderr': ''}}
        manifest = {'commit': 'a' * 40, 'tree': 'b' * 40, 'hana_nextest': cargo.fields()}
        self.assertEqual(trial.nextest_result(document, 'fixture-attempt', manifest).exit_code, 0)
        nextest = trial.HanaGpuRequest(('--test', 'shader_variants'), ('g6.2xlarge',))
        with self.assertRaises(ValueError):
            _ = trial.nextest_result(document, 'fixture-attempt', {**manifest, 'hana_nextest': nextest.fields()})
        with self.assertRaisesRegex(ValueError, 'runs only cargo check, build, doc, clippy'):
            _ = trial.HanaGpuRequest(('--workspace',), ('g6.2xlarge',), step=trial.CargoStep('fix'))

    def test_hana_preparation_refuses_a_toolchain_that_differs_from_the_source_pin(self) -> None:
        folder = aws_config.gpu_trial_root() / 'trial'
        source = folder / 'source'
        workflow = source / '.github/workflows/ci.yml'
        workflow.parent.mkdir(parents=True)
        _ = workflow.write_text('env:\n  HANA_NEXTEST_VERSION: "0.9.143"\n')
        trial.write_json(folder / 'request.json', {'repo': str(self.root), 'commit': 'a' * 40,
            'tools': {'nix': 'nix', 'nix-store': 'nix-store'}, 'limits': {},
            'hana_nextest': {'arguments': ['--test', 'shader_variants'], 'instance_types': ['g6.2xlarge']}})
        with (mock.patch.object(trial, 'nix_toolchain', return_value='/nix/store/fixture-toolchain'),
              mock.patch.object(trial, 'checked', return_value='cargo-nextest 0.9.142'),
              mock.patch.object(trial, 'cache_dependencies') as cache,
              mock.patch.object(trial, 'build_system') as build):
            with self.assertRaisesRegex(ValueError, 'does not match the Hana CI pin 0.9.143'):
                trial.prepare_worker(folder)
        cache.assert_not_called()
        build.assert_not_called()

    def test_hana_preparation_uses_the_pinned_release_in_the_guest_toolchain(self) -> None:
        toolchain = '/nix/store/fixture-toolchain'

        def checked(argv: Sequence[str], _cwd: Path, *, environment: Mapping[str, str]) -> str:
            if argv[:2] == ['nix', 'build']:
                expression = argv[argv.index('--expr') + 1]
                self.assertIn('cargo-nextest-0.9.143-x86_64-unknown-linux-musl.tar.gz', expression)
                self.assertRegex(expression, r'sha256 = "[a-f0-9]{64}"')
                self.assertIn('paths = [ nextest chosen ]', expression)
                self.assertNotIn('pkgs.cargo-nextest', expression)
                self.assertIn('overlays = [ host.inputs.rust-overlay.overlays.default ]', expression)
                return toolchain
            if argv[0] == toolchain + '/bin/cargo-nextest':
                self.assertEqual(argv[1:], ['nextest', '--version'])
                self.assertTrue(environment['PATH'].startswith(toolchain + '/bin:'))
                return 'cargo-nextest 0.9.143'
            if argv[0] == 'git':
                return 'b' * 40
            return 'fixture rust tools'

        def prepare(folder: Path, request: trial.HanaGpuRequest, expected_nvidia: bool) -> None:
            workflow = folder / 'source/.github/workflows/ci.yml'
            workflow.parent.mkdir(parents=True)
            _ = workflow.write_text('env:\n  HANA_NEXTEST_VERSION: "0.9.143"\n')
            for name in ('Cargo.lock', 'flake.lock'):
                _ = (folder / 'source' / name).write_text('fixture lock\n')
            _ = (folder / 'source.tar').write_text('fixture source\n')
            trial.write_json(folder / 'request.json', {'repo': str(self.root), 'commit': 'a' * 40,
                'tools': {'nix': 'nix', 'nix-store': 'nix-store', 'git': 'git'}, 'limits': {},
                'hana_nextest': request.fields()})

            def build(destination: Path, _source: Path, _env: Mapping[str, str], guest_toolchain: str, *,
                      inputs: Path, hana_nextest: bool, with_nvidia: bool) -> trial.BuiltGpuSystem:
                self.assertTrue(hana_nextest)
                self.assertEqual(with_nvidia, expected_nvidia)
                self.assertEqual(guest_toolchain, toolchain)
                _ = (inputs / 'closure.export').write_text('fixture file\n')
                for name in ('runtime.env', 'gpu-trial.nix'):
                    _ = (destination / name).write_text('fixture file\n')
                trial.write_json(destination / 'closure.json', {'roots': ['/nix/store/fixture-system']})
                return trial.BuiltGpuSystem('/nix/store/fixture-system', trial.digest(destination / 'closure.export'))

            with (mock.patch.object(trial, 'checked', side_effect=checked),
                  mock.patch.object(trial, 'scan_toolchain_wrappers'),
                  mock.patch.object(trial, 'cache_dependencies'),
                  mock.patch.object(trial, 'build_system', side_effect=build)):
                trial.prepare_worker(folder)
            manifest = gpu_trial_records.read_json(folder / 'manifest.json')
            self.assertEqual((manifest['toolchain'], manifest['nextest']), (toolchain, 'cargo-nextest 0.9.143'))
            self.assertEqual(gpu_trial_records.mapping(manifest['sha256'])['closure.export'], trial.digest(folder / 'closure.export'))

        for name, request, expected_nvidia in (
            ('gpu-test', trial.HanaGpuRequest(('--test', 'shader_variants'), ('g6.2xlarge',)), True),
            ('standard-check', trial.HanaGpuRequest(('--workspace',), ('c7a.4xlarge',), step=trial.CargoStep('check')), False),
            ('standard-test', trial.HanaGpuRequest(('--workspace', '-E', f'not ({GPU_GROUP_FILTER})'),
                                                   ('c7a.4xlarge',), step=trial.NextestStep('none')), False),
        ):
            with self.subTest(case=name):
                prepare(aws_config.gpu_trial_root() / name, request, expected_nvidia)

    def test_nextest_cli_keeps_real_preparation_hold_progress_on_stderr(self) -> None:
        install_gpu_route_fixture(self.root / 'targets', {'gpu_instance_types': ['g6.2xlarge']})
        override_fixture_settings(conf.path('cloud_gate'),
            'test_machines=g6.2xlarge gpu 8')
        holder = build_hold.Holder('fixture holder', datetime.now(UTC), 'fixture', build_hold.UnknownReleaseEta(), 'fixture')
        holds = build_hold.HomeHolds((holder,))
        attempt = 'f' * 64

        def service(folder: Path, _directory: Path, _settings: Path, _execute: Callable[[Sequence[str]], int]) -> int:
            request = gpu_trial_records.read_json(folder / 'request.json')
            box = folder / 'boxes/g6.2xlarge' / attempt
            box.mkdir(parents=True)
            trial.write_json(folder / 'manifest.json',
                             {'trial': folder.name, 'commit': 'a' * 40, 'tree': 'b' * 40,
                              'hana_nextest': request['hana_nextest']})
            trial.write_json(folder / 'online-result.json',
                             {'status': 'complete', 'attempt': attempt, 'instance_type': 'g6.2xlarge'})
            trial.write_json(box / 'finished.json', {'status': 'complete', 'nextest': {'attempt': attempt,
                'commit': 'a' * 40, 'tree': 'b' * 40, 'exit_code': 0, 'stdout': NEXTEST_PASSED, 'stderr': NEXTEST_PLAN}})
            return 0

        stdout, stderr = StringIO(), StringIO()
        with (mock.patch.object(trial, 'checked', return_value='a' * 40),
              mock.patch.object(trial, 'export_source', return_value=self.root),
              mock.patch.object(trial, 'preflight', return_value={}),
              mock.patch.object(build_hold, 'home_holds', return_value=holds),
              mock.patch.object(build_targets, 'caller_waits_on_hold', side_effect=[True, False, False]),
              mock.patch.object(gate, 'local_release_waiter'),
              mock.patch.object(trial, 'preparation_place') as admission,
              mock.patch.object(trial, 'start_service', side_effect=service),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            context = cast(mock.MagicMock, admission.return_value)
            place = cast(mock.MagicMock, cast(mock.MagicMock, context.__enter__).return_value)
            popen = cast(mock.MagicMock, place.popen)
            wait = cast(mock.MagicMock, cast(mock.MagicMock, popen.return_value).wait)
            wait.return_value = 0
            code = trial.main(['nextest', '--repo', str(self.root), '--commit', 'HEAD',
                               '--instance-types', 'g6.2xlarge', '--', '--test', 'shader_variants'])
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(gpu_trial_records.mapping(cast(object, json.loads(stdout.getvalue())))['attempt'], attempt)
        self.assertIn('held by fixture holder', stderr.getvalue())
        self.assertIn('Gate hold: released', stderr.getvalue())

    def test_nextest_cli_refuses_aws_off_before_preparation(self) -> None:
        install_gpu_route_fixture(self.root / 'targets', {'gpu_instance_types': ['g4dn.2xlarge', 'g6.2xlarge']})
        _ = write_config_fixture(conf.path('build_targets'), 'enabled.hana-gpu=off')
        errors = StringIO()
        with (mock.patch.object(trial, 'prepare_locked') as prepare, redirect_stderr(errors)):
            code = trial.main(['nextest', '--repo', str(self.root), '--commit', 'HEAD',
                               '--instance-types', 'g6.2xlarge', '--', '--test', 'shader_variants'])
        self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT)
        self.assertIn(hana_placement_adapter.GPU_SETUP_REQUIRED, errors.getvalue())
        prepare.assert_not_called()

    def test_environment_removes_software_overrides(self) -> None:
        with mock.patch.dict(os.environ, {'VK_DRIVER_FILES': 'lavapipe.json', 'LIBGL_ALWAYS_SOFTWARE': '1',
                                         'CARGO_ENCODED_RUSTFLAGS': '-Ctarget-cpu=native'}):
            environment = trial.trial_environment()
        self.assertNotIn('VK_DRIVER_FILES', environment)
        self.assertNotIn('LIBGL_ALWAYS_SOFTWARE', environment)
        self.assertNotIn('CARGO_ENCODED_RUSTFLAGS', environment)
        self.assertEqual(environment['WGPU_BACKEND'], 'vulkan')
        self.assertNotIn('native', environment['RUSTFLAGS'])

    def test_wrapper_keeps_exit_status_and_kernel_rss(self) -> None:
        script = self.root / 'test.py'
        _ = script.write_text('import sys\ndata = bytearray(24 * 1024 * 1024)\nsys.exit(int(sys.argv[1]))\n')
        for status in (0, 7):
            folder = self.root / str(status)
            result = subprocess.run([sys.executable, str(trial.WRAPPER), sys.executable, str(script), str(status)],
                                    env={**os.environ, 'GPU_TRIAL_SAMPLES': str(folder), 'NEXTEST_BINARY_ID': 'fixture'},
                                    check=False, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, status, result.stderr)
            row = gpu_trial_records.read_json(next(folder.glob('*.json')))
            self.assertEqual(row['status'], status)
            self.assertGreater(float(cast(float, row['largest_process_peak_rss_kib'])), 24 * 1024)
            self.assertGreater(float(cast(float, row['wall_s'])), 0)

    def test_wrapper_preserves_signal_status(self) -> None:
        script = self.root / 'signal_child.py'
        _ = script.write_text('import os, signal\nos.kill(os.getpid(), signal.SIGTERM)\n')
        result = subprocess.run([sys.executable, str(trial.WRAPPER), sys.executable, str(script)],
                                env={**os.environ, 'GPU_TRIAL_SAMPLES': str(self.root / 'samples'),
                                     'NEXTEST_BINARY_ID': 'fixture'}, check=False, capture_output=True,
                                timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, -signal.SIGTERM, result.stderr)
        row = gpu_trial_records.read_json(next((self.root / 'samples').glob('*.json')))
        self.assertEqual(row['status'], -signal.SIGTERM)

    def test_wrapper_does_not_measure_listing(self) -> None:
        script = self.root / 'list_child.py'
        _ = script.write_text('print("fixture: test")\n')
        folder = self.root / 'listing'
        result = subprocess.run([sys.executable, str(trial.WRAPPER), sys.executable, str(script), '--list'],
                                env={**os.environ, 'GPU_TRIAL_SAMPLES': str(folder)},
                                check=False, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b'fixture: test\n')
        self.assertFalse(folder.exists())

    def test_comparison_rules(self) -> None:
        good = trial.TestSample(0, 1.2, 100)
        bad = trial.TestSample(1, 1.4, 110)
        same = trial.MachineTestPair(good, good)
        different = trial.MachineTestPair(bad, bad)
        flaky = trial.MachineTestPair(good, bad)
        incomplete = trial.MachineTestPair(good, trial.IncompleteTest('The test did not finish'))
        for candidate, verdict in ((same, 'same'), (different, 'difference'),
                                   (flaky, 'flaky'), (incomplete, 'incomplete')):
            with self.subTest(verdict=verdict):
                self.assertEqual(trial.comparison(same, candidate), verdict)
                self.assertEqual(trial.comparison(flaky, candidate), 'inconclusive')
        self.assertEqual(trial.comparison(incomplete, same), 'incomplete')

    def test_nextest_service_supplies_the_user_runtime_directory(self) -> None:
        install_gpu_route_fixture(self.root / 'targets', {'gpu_instance_types': ['g4dn.2xlarge', 'g6.2xlarge']})
        request = trial.HanaGpuRequest(('--test', 'fixture'), ('g6.2xlarge',))
        trial_id = 'a' * 32
        manifest = trial.ValidatedTrialManifest(
            {'trial': trial_id, 'hana_nextest': {
                'arguments': list(request.arguments), 'instance_types': list(request.instance_types)}},
            trial.ValidatedManifestIdentity(trial_id, '', (0, 0, 0, 0, 0), aws_config.gpu_trial_root() / trial_id))
        client = mock.Mock(wait=mock.Mock(return_value=7))
        with (mock.patch.dict(os.environ),
              mock.patch.object(trial, 'uuid4', return_value=UUID(hex=trial_id)),
              mock.patch.object(trial, 'prepare_locked'),
              mock.patch.object(trial, 'validate_prepared', return_value=manifest),
              mock.patch.object(subprocess, 'Popen', return_value=nullcontext(client)) as start):
            _ = os.environ.pop('XDG_RUNTIME_DIR', None)
            with self.assertRaisesRegex(ValueError, 'The Hana GPU worker exited with status 7 and has no result'):
                _ = trial.run_nextest(self.root, 'a' * 40, request)
        environment = cast(dict[str, str], start.call_args.kwargs.get('env', {}))
        self.assertEqual(environment.get('XDG_RUNTIME_DIR'), f'/run/user/{os.getuid()}')
        start.assert_called_once_with(mock.ANY, stdout=sys.stderr, env=mock.ANY)
        command = cast(list[str], start.call_args.args[0])
        self.assertEqual(command[:2], ['systemd-run', '--user'])
        self.assertIn('--unit=' + trial.gpu_service_name(trial_id), command)

    def test_assigned_gpu_stop_supplies_the_user_runtime_directory(self) -> None:
        trial_id = 'a' * 32
        with (mock.patch.dict(os.environ),
              mock.patch.object(trial, 'assigned_gpu_cleanup_pending', return_value=True),
              mock.patch.object(gpu_trial_records, 'assigned_gpu_cleanup_confirmed', return_value=False),
              mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 7, stderr='')) as stop):
            _ = os.environ.pop('XDG_RUNTIME_DIR', None)
            self.assertEqual(trial.stop_assigned_gpu_service(trial_id), 7)
        environment = cast(dict[str, str], stop.call_args.kwargs.get('env', {}))
        self.assertEqual(environment.get('XDG_RUNTIME_DIR'), f'/run/user/{os.getuid()}')
        stop.assert_called_once_with(['systemctl', '--user', 'stop', trial.gpu_service_name(trial_id) + '.service'],
                                     stderr=subprocess.PIPE, text=True, check=False, env=mock.ANY)

    def test_assigned_gpu_stop_ignores_only_exit_status_five(self) -> None:
        trial_id = 'a' * 32
        unit = trial.gpu_service_name(trial_id) + '.service'
        absent = f'Failed to stop {unit}: Unit {unit} not loaded.\n'
        denied = f'Failed to stop {unit}: Access denied\n'
        for code, diagnostic, status, shown in ((5, absent, 0, ''), (1, denied, 1, denied), (1, absent, 1, absent)):
            with (self.subTest(code=code, diagnostic=diagnostic),
                  mock.patch.object(trial, 'assigned_gpu_cleanup_pending', return_value=False),
                  mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], code, stderr=diagnostic)),
                  redirect_stderr(StringIO()) as errors):
                self.assertEqual(trial.stop_assigned_gpu_service(trial_id), status)
                self.assertEqual(errors.getvalue(), shown)

    def test_nextest_worker_exit_without_manifest_keeps_the_exit_reason(self) -> None:
        install_gpu_route_fixture(self.root / 'targets', {'gpu_instance_types': ['g4dn.2xlarge', 'g6.2xlarge']})
        request = trial.HanaGpuRequest(('--test', 'fixture'), ('g6.2xlarge',))
        with (mock.patch.object(trial, 'prepare_locked'),
              mock.patch.object(trial, 'start_service', return_value=7),
              mock.patch.object(trial, 'remove_run_inputs') as remove,
              self.assertRaisesRegex(ValueError, 'The Hana GPU worker exited with status 7 and has no result')):
            _ = trial.run_nextest(self.root, 'a' * 40, request)
        remove.assert_not_called()

    def test_new_prepare_keeps_previous_folders_and_reports_each_one(self) -> None:
        root = aws_config.gpu_trial_root()
        root.mkdir(parents=True)
        outside = self.root / 'outside'
        outside.mkdir()
        _ = (outside / 'keep').write_text('fixture outside data')
        for name in ('prepared', 'failed', 'abandoned'):
            previous = root / name
            previous.mkdir()
            _ = (previous / 'closure.export').write_bytes(b'fixture old closure')
            (previous / 'profile').symlink_to(outside, target_is_directory=True)
        first = root / 'first'
        with redirect_stderr(StringIO()) as output, trial.new_trial(first):
            self.assertTrue(first.is_dir())
            _ = (first / 'manifest.json').write_text('fixture prepared')
        self.assertEqual(output.getvalue().splitlines(), [
            f'kept for a manual removal list: {root / name} (gpu_size_trial, earlier trial)'
            for name in ('abandoned', 'failed', 'prepared')])
        for name in ('prepared', 'failed', 'abandoned'):
            self.assertEqual((root / name / 'closure.export').read_bytes(), b'fixture old closure')
            self.assertTrue((root / name / 'profile').is_symlink())
        second = root / 'second'
        with trial.new_trial(second):
            self.assertEqual((first / 'manifest.json').read_text(), 'fixture prepared')
            self.assertTrue(second.is_dir())
        self.assertEqual((outside / 'keep').read_text(), 'fixture outside data')

    def test_new_prepare_refuses_to_stack_while_a_folder_is_held(self) -> None:
        root = aws_config.gpu_trial_root()
        current = root / 'held'
        with trial.new_trial(current):
            _ = (current / 'closure.export').write_bytes(b'fixture held closure')
            abandoned = root / 'abandoned'
            abandoned.mkdir()
            _ = (abandoned / 'source.tar').write_bytes(b'fixture old source')
            with self.assertRaisesRegex(ValueError, 'held by a live run'):
                with trial.new_trial(root / 'next'):
                    self.fail('A second preparation must not start')
            self.assertEqual((current / 'closure.export').read_bytes(), b'fixture held closure')
            self.assertEqual((abandoned / 'source.tar').read_bytes(), b'fixture old source')
            self.assertFalse((root / 'next').exists())
        with trial.new_trial(root / 'next'):
            self.assertEqual((current / 'closure.export').read_bytes(), b'fixture held closure')

    def test_invalid_host_folders_never_remove_inputs(self) -> None:
        root = aws_config.gpu_trial_root()
        current = root / 'current'
        current.mkdir(parents=True)
        outside = self.root / 'outside'
        outside.mkdir()
        nested = root / 'group/trial'
        nested.mkdir(parents=True)
        alias = root / 'alias'
        alias.symlink_to(current, target_is_directory=True)
        outside_alias = root / 'outside-alias'
        outside_alias.symlink_to(outside, target_is_directory=True)
        parent_alias = self.root / 'root-alias'
        parent_alias.symlink_to(root, target_is_directory=True)
        for folder in (current, outside, nested):
            _ = (folder / 'closure.export').write_text('fixture input')
        before = set(root.iterdir())
        for folder in (nested, outside, alias, outside_alias, parent_alias / 'current', root / '.locks'):
            with self.subTest(folder=folder):
                with self.assertRaisesRegex(ValueError, 'canonical direct child'):
                    with trial.new_trial(folder):
                        self.fail('An invalid preparation must not start')
                with self.assertRaisesRegex(ValueError, 'canonical direct child'):
                    with trial.held_trial(folder):
                        self.fail('An invalid folder must not acquire a lock')
                with self.assertRaisesRegex(ValueError, 'canonical direct child'):
                    _ = gpu_trial_records.host_trial_folder(folder)
                for command in ('prepare', 'compare'):
                    with redirect_stderr(StringIO()):
                        self.assertEqual(trial.main([command, '--trial-folder', str(folder)]), 1)
                self.assertEqual(set(root.iterdir()), before)
                for saved in (current, outside, nested):
                    self.assertEqual((saved / 'closure.export').read_text(), 'fixture input')
                    self.assertFalse((saved / 'inputs-removed.json').exists())
        with redirect_stderr(StringIO()) as output, trial.new_trial(root / 'next'):
            self.assertTrue((root / 'next').is_dir())
        for linked in (alias, outside_alias):
            self.assertIn(f'kept for a manual removal list: {linked} (gpu_size_trial, earlier trial)',
                          output.getvalue().splitlines())
        self.assertEqual(set(root.iterdir()), before | {root / 'controller.lock', root / '.locks', root / 'next'})
        self.assertTrue((current / 'closure.export').is_file())
        self.assertTrue((nested / 'closure.export').is_file())
        self.assertTrue(alias.is_symlink())
        self.assertTrue(outside_alias.is_symlink())

    def test_cleanup_refuses_a_trial_under_the_destination_of_a_linked_root(self) -> None:
        destination = self.root / 'destination'
        folder = destination / 'trial'
        folder.mkdir(parents=True)
        artifact = folder / 'payload.tar'
        _ = artifact.write_bytes(b'fixture payload')
        root_link = self.root / 'root-link'
        root_link.symlink_to(destination, target_is_directory=True)
        ancestor_link = self.root / 'ancestor-link'
        ancestor_link.symlink_to(self.root, target_is_directory=True)
        for root in (root_link, ancestor_link / destination.name):
            with (self.subTest(root=root), mock.patch.object(aws_config, 'gpu_trial_root', return_value=root),
                  self.assertRaisesRegex(ValueError, 'GPU trial root must be canonical')):
                _ = gpu_trial_records.host_trial_folder(folder)
            self.assertEqual(artifact.read_bytes(), b'fixture payload')
            self.assertFalse((folder / 'inputs-removed.json').exists())

    def test_run_cleanup_refuses_paths_outside_the_run_or_below_a_link(self) -> None:
        root = aws_config.gpu_trial_root()
        folder = root / 'current'
        folder.mkdir(parents=True)
        previous = root / 'previous'
        previous.mkdir()
        kept = previous / 'artifact'
        _ = kept.write_text('fixture data')
        alias = folder / 'alias'
        alias.symlink_to(previous, target_is_directory=True)
        for remove in (trial.remove_trial_file, trial.remove_trial_folder):
            for path in (folder, kept, alias / 'artifact', folder / '../previous/artifact'):
                with (self.subTest(remove=remove.__name__, path=path),
                      self.assertRaisesRegex(ValueError, 'expected an entry below')):
                    remove(folder, path)
        self.assertEqual(kept.read_text(), 'fixture data')
        with self.assertRaisesRegex(ValueError, 'expected an owned directory'):
            trial.remove_trial_folder(folder, alias)
        self.assertTrue(alias.is_symlink())
        trial.remove_trial_file(folder, alias)
        self.assertFalse(alias.is_symlink())
        self.assertEqual(kept.read_text(), 'fixture data')

    def test_run_input_cleanup_refuses_a_payload_directory_and_removes_other_inputs_after_retry(self) -> None:
        folder = aws_config.gpu_trial_root() / 'current'
        payload = folder / 'payload.tar'
        payload.mkdir(parents=True)
        kept = payload / 'artifact'
        _ = kept.write_bytes(b'fixture data')
        trial.write_json(folder / 'manifest.json',
                         {'trial': folder.name, 'schema': 2, 'toolchain_source': 'nix', 'state': 'prepared', 'sha256': {}})
        identity = trial.validate_prepared(folder).identity
        inputs = [folder / name for name in trial.RUN_INPUT_NAMES]
        for path in inputs:
            if path.name == 'cargo-home':
                path.mkdir()
            elif path != payload:
                _ = path.write_bytes(b'fixture input')
        with (redirect_stderr(StringIO()) as output,
              self.assertRaisesRegex(ValueError, 'expected a regular file without links')):
            trial.remove_run_inputs(folder, 1, identity)
        self.assertEqual(len(output.getvalue().splitlines()), len(inputs))
        for path in inputs:
            self.assertTrue(path.exists())
            self.assertIn(f'kept for a manual removal list: {path} (gpu_size_trial,', output.getvalue())
        self.assertEqual(kept.read_bytes(), b'fixture data')
        self.assertFalse((folder / 'inputs-removed.json').exists())
        self.assertFalse((folder / 'inputs-removal-authorized.json').exists())

        _ = payload.rename(folder / 'kept-directory')
        trial.remove_run_inputs(folder, 2, identity)
        self.assertTrue(all(not path.exists() for path in inputs))
        self.assertEqual((folder / 'kept-directory/artifact').read_bytes(), b'fixture data')
        self.assertEqual(gpu_trial_records.read_json(folder / 'inputs-removed.json'), {'at': 2})

    def test_cargo_home_archive_ignores_times_and_owners(self) -> None:
        cargo_home = self.root / 'cargo-home'
        cargo_home.mkdir()
        dependency = cargo_home / 'dependency'
        _ = dependency.write_text('fixture crate')
        os.link(dependency, cargo_home / 'second-dependency')
        trackers = ('.global-cache', '.package-cache', '.package-cache-mutate')
        for name in trackers:
            _ = (cargo_home / name).write_text('first prepare')
        first = self.root / 'first.tar'
        trial.archive_cargo_home(cargo_home, first)

        gettarinfo = tarfile.TarFile.gettarinfo

        def another_owner(archive: tarfile.TarFile, name: str | os.PathLike[str],
                          arcname: str | None = None) -> tarfile.TarInfo:
            entry = gettarinfo(archive, name, arcname)
            entry.uid += 1000
            entry.gid += 1000
            entry.uname = 'fixture-user'
            entry.gname = 'fixture-group'
            return entry

        for case, contents in (('same crate', 'fixture crate'), ('changed crate', 'new crate')):
            with self.subTest(case=case):
                folder = self.root / case / 'cargo-home'
                folder.mkdir(parents=True)
                for name, content in (('dependency', contents), ('second-dependency', 'fixture crate')):
                    path = folder / name
                    _ = path.write_text(content)
                    os.utime(path, (1600000000, 1600000000))
                for name in trackers:
                    _ = (folder / name).write_text('later prepare')
                os.utime(folder, (1600000001, 1600000001))
                other = folder.parent / 'cargo-home.tar'
                with mock.patch.object(tarfile.TarFile, 'gettarinfo', new=another_owner):
                    trial.archive_cargo_home(folder, other)
                self.assertEqual(trial.digest(first) == trial.digest(other), case == 'same crate')
                with tarfile.open(other) as archive:
                    self.assertEqual(archive.getnames(), ['cargo-home', 'cargo-home/dependency',
                                                         'cargo-home/second-dependency'])
                    for entry in archive.getmembers()[1:]:
                        self.assertTrue(entry.isreg())
                        self.assertEqual((entry.uid, entry.gid, entry.uname, entry.gname, entry.mtime),
                                         (0, 0, '', '', 0))

    def test_closure_cache_reuses_the_export_and_keeps_unlinked_entries(self) -> None:
        root = aws_config.gpu_trial_root()
        first, second, third = (root / name for name in ('first', 'second', 'third'))
        for folder in (first, second, third):
            folder.mkdir(parents=True)
        roots = ('/nix/store/' + 'b' * 32 + '-fixture-b', '/nix/store/' + 'a' * 32 + '-fixture-a')
        changed = ('/nix/store/' + 'c' * 32 + '-fixture-c',)
        public = '/nix/store/' + 'd' * 32 + '-public'
        other_public = '/nix/store/' + 'f' * 32 + '-other-public'
        public_request, other_request = ('/' + char * 32 + '.narinfo' for char in 'df')
        fixture_store = self.root / 'binary-cache'
        fixture_store.mkdir()
        cache_info = 'StoreDir: /nix/store\nWantMassQuery: 0\nPriority: 40\n'
        _ = (fixture_store / 'nix-cache-info').write_text(cache_info)
        key_file = self.root / 'fixture-key'
        nix = ['nix', '--extra-experimental-features', 'nix-command']
        secret = subprocess.check_output([*nix, 'key', 'generate-secret', '--key-name', 'fixture-cache'],
                                         timeout=TEST_HANG_GUARD_SECS)
        _ = key_file.write_bytes(secret)
        key = subprocess.run([*nix, 'key', 'convert-secret-to-public'], input=secret, capture_output=True,
                             check=True, timeout=TEST_HANG_GUARD_SECS).stdout.decode().strip()
        public_answers: dict[str, str] = {}
        for request, path in ((public_request, public), (other_request, other_public)):
            narinfo = fixture_store / request.removeprefix('/')
            hash_field = 'sha256:' + '0' * 52
            _ = narinfo.write_text(f'StorePath: {path}\nURL: nar/fixture.nar\nCompression: none\n' +
                                   f'FileHash: {hash_field}\nFileSize: 32\nNarHash: {hash_field}\nNarSize: 32\n')
            _ = subprocess.run([*nix, 'store', 'sign', '--store', fixture_store.as_uri(), '--key-file',
                                str(key_file), '--', path], capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
            public_answers[request] = narinfo.read_text()
        queries: list[str] = []

        class NarinfoHandler(BaseHTTPRequestHandler):
            def do_HEAD(self) -> None:
                if self.path not in public_answers:
                    queries.append(self.path)
                self.send_response(200 if self.path in public_answers else 404)
                self.end_headers()

            def do_GET(self) -> None:
                if self.path == '/nix-cache-info':
                    self.send_response(200)
                    self.end_headers()
                    _ = self.wfile.write(cache_info.encode())
                    return
                if self.path in public_answers:
                    queries.append(self.path)
                self.send_response(200 if self.path in public_answers else 404)
                self.end_headers()
                _ = self.wfile.write(public_answers.get(self.path, '').encode())

        server = self.enterContext(HTTPServer(('127.0.0.1', 0), NarinfoHandler))
        serves = Thread(target=server.serve_forever)
        serves.start()
        self.addCleanup(serves.join)
        self.addCleanup(server.shutdown)
        cache = root / gpu_trial_records.CLOSURE_CACHE
        entry = cache / trial.closure_root_key(roots)
        shared = entry / 'closure.export'
        export = mock.Mock(side_effect=write_fixture_closure)
        with (mock.patch.object(trial, 'PUBLIC_NIX_CACHE', f'http://127.0.0.1:{server.server_port}'),
              mock.patch.object(trial, 'PUBLIC_NIX_KEY', key)):
            first_paths = trial.classify_closure_paths(first, (*roots, public), 'nix', os.environ)
            second_paths = trial.classify_closure_paths(second, (*reversed(roots), roots[0], public, other_public),
                                                       'nix', os.environ)
            with mock.patch.object(subprocess, 'run', export):
                checksum = trial.cache_closure_export(first, 'nix-store', first_paths.export_paths, {})
                self.assertEqual(trial.cache_closure_export(second, 'nix-store', second_paths.export_paths, {}), checksum)
            self.assertEqual(first_paths.public_paths, (public,))
            self.assertEqual(second_paths.public_paths, (public, other_public))
            private_requests = ['/' + 'a' * 32 + '.narinfo', '/' + 'b' * 32 + '.narinfo']
            self.assertCountEqual(queries, [*private_requests, *private_requests, *public_answers])
            export.assert_called_once()
            assert export.call_args is not None
            self.assertEqual(export.call_args.args, (['nix-store', '--export', *sorted(roots)],))
            self.assertEqual((entry / 'sha256').read_text(), checksum + '\n')
            self.assertEqual(shared.stat().st_nlink, 3)
            for folder, paths in ((first, first_paths), (second, second_paths)):
                closure = folder / 'closure.export'
                self.assertTrue(closure.samefile(shared))
                trial.write_json(folder / 'closure.json', {'roots': [*roots, *paths.public_paths], **asdict(paths)})
                trial.write_json(folder / 'manifest.json', {'trial': folder.name, 'schema': 2, 'toolchain_source': 'nix',
                                 'state': 'prepared', 'sha256': {'closure.export': checksum}})
                trial.remove_run_inputs(folder, 1, trial.validate_prepared(folder).identity)
                self.assertFalse(closure.exists())
                self.assertTrue(shared.is_file())
            self.assertEqual(shared.stat().st_nlink, 1)
            with mock.patch.object(subprocess, 'run', export):
                _ = trial.cache_closure_export(third, 'nix-store', changed, {})
            self.assertEqual(export.call_count, 2)
            answer_file = cache / trial.NARINFO_CACHE
            saved = gpu_trial_records.read_json(answer_file)
            self.assertCountEqual(saved, [public, other_public])
            expired = max(ledger.instant(saved, path) for path in saved) + 86400
            valid = public_answers[other_request]
            public_answers[public_request] = valid
            public_answers[other_request] = valid.replace('Sig: fixture-cache:', 'Sig: different-key:')
            queries.clear()
            with mock.patch.object(time, 'time', return_value=expired):
                for path in (public, other_public):
                    with self.subTest(path=path):
                        classified = trial.classify_closure_paths(third, (path,), 'nix', os.environ)
                        self.assertEqual(classified.export_paths, (path,))
                self.assertEqual(gpu_trial_records.read_json(answer_file), {})
            self.assertCountEqual(queries, public_answers)
            for label, invalid in (
                ('no URL', valid.replace('URL: nar/fixture.nar\n', '')),
                ('zero-filled signature', re.sub(r'(?m)^Sig: fixture-cache:.*$',
                    'Sig: fixture-cache:' + base64.b64encode(bytes(64)).decode(), valid)),
            ):
                with self.subTest(reply=label):
                    public_answers[other_request] = invalid
                    classified = trial.classify_closure_paths(third, (other_public,), 'nix', os.environ)
                    self.assertEqual(classified.export_paths, (other_public,))
        self.assertEqual(trial.digest(shared), checksum)
        self.assertTrue((third / 'closure.export').samefile(cache / trial.closure_root_key(changed) / 'closure.export'))

    def test_closure_cache_syncs_files_and_folders_before_linking_the_export(self) -> None:
        root = aws_config.gpu_trial_root()
        folder = root / 'trial'
        folder.mkdir(parents=True)
        roots = ('/nix/store/fixture',)
        cache = root / gpu_trial_records.CLOSURE_CACHE
        entry = cache / trial.closure_root_key(roots)
        closure = folder / 'closure.export'
        synced: list[tuple[int, bool]] = []

        def record_sync(descriptor: int) -> None:
            self.assertFalse(closure.exists())
            synced.append((os.fstat(descriptor).st_ino, entry.exists()))

        with (mock.patch.object(subprocess, 'run', side_effect=write_fixture_closure),
              mock.patch.object(os, 'fsync', side_effect=record_sync)):
            _ = trial.cache_closure_export(folder, 'nix-store', roots, {})

        self.assertEqual(synced, [
            ((entry / 'closure.export').stat().st_ino, False),
            ((entry / 'sha256').stat().st_ino, False),
            (entry.stat().st_ino, False),
            (cache.stat().st_ino, True),
            (root.stat().st_ino, True),
        ])
        self.assertTrue(closure.samefile(entry / 'closure.export'))

    def test_closure_cache_repairs_an_interrupted_removal(self) -> None:
        root = aws_config.gpu_trial_root()
        cache = root / gpu_trial_records.CLOSURE_CACHE
        for state in ('checksum', 'empty', 'linked folder', 'linked export'):
            with self.subTest(state=state):
                folder = root / state
                folder.mkdir(parents=True)
                roots = (state,)
                entry = cache / trial.closure_root_key(roots)
                export = entry / 'closure.export'
                if state == 'linked folder':
                    entry.symlink_to(folder)
                else:
                    entry.mkdir(parents=True)
                if state == 'checksum':
                    _ = (entry / 'sha256').write_text('old checksum')
                if state == 'linked export':
                    export.symlink_to(folder / 'missing')
                with mock.patch.object(subprocess, 'run', side_effect=write_fixture_closure):
                    if state.startswith('linked'):
                        with self.assertRaises(ValueError):
                            _ = trial.cache_closure_export(folder, 'nix-store', roots, {})
                        continue
                    checksum = trial.cache_closure_export(folder, 'nix-store', roots, {})
                self.assertEqual(export.read_bytes(), b'fixture closure.export')
                self.assertEqual(checksum, trial.digest(export))
                self.assertEqual((entry / 'sha256').read_text(), checksum + '\n')
                self.assertTrue(export.samefile(folder / 'closure.export'))

    def test_interrupted_closure_export_never_publishes_a_partial_entry(self) -> None:
        folder = aws_config.gpu_trial_root() / 'trial'
        folder.mkdir(parents=True)
        roots = ('/nix/store/fixture',)

        def interrupted(_arguments: Sequence[str], *, stdout: BinaryIO, **_options: object) -> None:
            _ = stdout.write(b'partial')
            raise KeyboardInterrupt

        cache = aws_config.gpu_trial_root() / gpu_trial_records.CLOSURE_CACHE
        with mock.patch.object(subprocess, 'run', side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                _ = trial.cache_closure_export(folder, 'nix-store', roots, {})
        self.assertFalse((folder / 'closure.export').exists())
        self.assertEqual([path.name for path in cache.iterdir()], ['controller.lock'])
        stale = cache / '.partial' / 'closure.export'
        stale.parent.mkdir()
        _ = stale.write_bytes(b'interrupted export from an earlier process')
        with mock.patch.object(subprocess, 'run', side_effect=write_fixture_closure) as export:
            checksum = trial.cache_closure_export(folder, 'nix-store', roots, {})
        export.assert_called_once()
        self.assertEqual(stale.read_bytes(), b'interrupted export from an earlier process')
        self.assertEqual(trial.digest(folder / 'closure.export'), checksum)
        self.assertEqual((folder / 'closure.export').read_bytes(), b'fixture closure.export')

    def test_run_input_cleanup_refuses_a_link_to_a_different_inode(self) -> None:
        folder = aws_config.gpu_trial_root() / 'trial'
        folder.mkdir(parents=True)
        roots = ('/nix/store/fixture',)
        with mock.patch.object(subprocess, 'run', side_effect=write_fixture_closure):
            checksum = trial.cache_closure_export(folder, 'nix-store', roots, {})
        trial.write_json(folder / 'closure.json', {'roots': list(roots)})
        trial.write_json(folder / 'manifest.json', {'trial': folder.name, 'schema': 2, 'toolchain_source': 'nix',
                         'state': 'prepared', 'sha256': {'closure.export': checksum}})
        closure = folder / 'closure.export'
        foreign = self.root / 'foreign'
        _ = shutil.copyfile(closure, foreign)
        closure.unlink()
        os.link(foreign, closure)
        identity = trial.validate_prepared(folder).identity
        with (redirect_stderr(StringIO()), self.assertRaisesRegex(ValueError, 'link to the cached closure')):
            trial.remove_run_inputs(folder, 1, identity)
        self.assertTrue(closure.samefile(foreign))
        self.assertFalse((folder / 'inputs-removal-authorized.json').exists())
        self.assertFalse((folder / 'inputs-removed.json').exists())

    def test_measurement_removes_large_workspaces_on_every_exit(self) -> None:
        source = self.root / 'measurement-source'
        (source / '.config').mkdir(parents=True)
        _ = (source / '.config/nextest.toml').write_text('[profile.ci]\n')
        for status in (0, 100, 96, 'error'):
            with self.subTest(status=status):
                folder = aws_config.gpu_trial_root() / ('measurement-' + str(status))
                folder.mkdir(parents=True)
                trial.write_json(folder / 'request.json', {'commit': 'fixture-commit'})
                _ = (folder / 'hana-tests.tar.zst').write_bytes(b'fixture archive')
                calls: list[Path] = []
                def execute(argv: Sequence[str], **options: object) -> subprocess.CompletedProcess[bytes]:
                    run = Path(argv[argv.index('--extract-to') + 1]).parent
                    for previous in calls:
                        self.assertFalse((previous / 'archive').exists())
                        self.assertFalse((previous / 'source').exists())
                    calls.append(run)
                    _ = (run / 'archive/binary').write_bytes(b'fixture extracted binary')
                    (run / 'cargo-target').mkdir()
                    _ = (run / 'cargo-target/output').write_bytes(b'fixture build output')
                    _ = (run / 'junit.xml').write_text('<testsuites/>')
                    (run / 'samples').mkdir()
                    trial.write_json(run / 'samples/test.json', {'fixture': True})
                    _ = cast(BinaryIO, options['stdout']).write(b'fixture nextest log\n')
                    if status == 'error':
                        raise OSError('fixture nextest process error')
                    return subprocess.CompletedProcess(argv, int(status), b'', b'')
                with (mock.patch.object(trial, 'checked', return_value=HARDWARE),
                      mock.patch.object(subprocess, 'run', side_effect=execute)):
                    if status == 'error':
                        with self.assertRaisesRegex(OSError, 'fixture nextest process error'):
                            trial.measure_machine(folder, 'natedev', source, {}, prefix=())
                    elif status == 96:
                        with self.assertRaisesRegex(ValueError, 'exit 96'):
                            trial.measure_machine(folder, 'natedev', source, {}, prefix=())
                    else:
                        trial.measure_machine(folder, 'natedev', source, {}, prefix=())
                self.assertEqual(len(calls), 2 if status in (0, 100) else 1)
                for run in calls:
                    for name in ('archive', 'source', 'cargo-target'):
                        self.assertFalse((run / name).exists())
                    for name in ('junit.xml', 'samples/test.json', 'nextest.log'):
                        self.assertTrue((run / name).is_file())

    def test_preparation_place_is_a_build_row_of_the_trial_repository(self) -> None:
        source = aws_config.gpu_trial_root() / 'trial/source'
        hold = gate.BuildHoldWait()
        configuration = admission_configuration_fixture()
        first = configuration.program_first_peaks['test-affected']
        with (mock.patch.object(step_estimator, 'memory_config', return_value=configuration),
              mock.patch.object(repository, 'repo_name', return_value='hana') as name,
              mock.patch.object(trial, 'queue_place') as place):
            with trial.preparation_place(self.root, source, hold):
                pass
        name.assert_called_once_with(str(self.root))
        place.assert_called_once_with('build', source,
            sizing=admission_records.HistoryPeakSizing(first, admission_records.FirstProgramPeak(first), 0.0),
            row=RepositoryProgramRow('hana'), before_check=AdmissionHoldCheck(hold.wait_until_free, hold.admits),
            trace_sampling=admission_wire.ProcessTreeTraceSampling())

    def test_preparation_place_refuses_a_source_without_a_repository_name(self) -> None:
        with (mock.patch.object(repository, 'repo_name', return_value=None),
              mock.patch.object(trial, 'queue_place') as place):
            with self.assertRaisesRegex(GateRefused, 'Cannot read the repository name'):
                with trial.preparation_place(self.root, aws_config.gpu_trial_root() / 'trial/source', gate.BuildHoldWait()):
                    self.fail('the preparation took a place without a repository name')
        place.assert_not_called()

    def test_prepare_stops_before_build_when_hold_refuses(self) -> None:
        outside = self.root / 'outside'
        outside.mkdir()
        _ = (outside / 'keep').write_text('fixture')

        def export(_repo: Path, _commit: str, folder: Path) -> Path:
            source = folder / 'source'
            source.mkdir()
            _ = (source / 'artifact').write_text('fixture')
            _ = (folder / 'source.tar').write_bytes(b'fixture')
            for name in ('toolchain-profile', 'runtime-profile', 'runtime-profile-1-link', 'system-profile'):
                (folder / name).symlink_to(outside, target_is_directory=True)
            return source

        with (mock.patch.object(trial, 'checked', return_value='a' * 40) as command,
              mock.patch.object(trial, 'export_source', side_effect=export),
              mock.patch.object(trial, 'preflight', return_value={}),
              mock.patch.object(gate.BuildHoldWait, 'wait_until_free', side_effect=GateRefused('held')),
              mock.patch.object(trial, 'preparation_place') as admission):
            with self.assertRaisesRegex(GateRefused, 'held'):
                trial.prepare(self.root, 'HEAD', aws_config.gpu_trial_root() / 'trial')
        admission.assert_not_called()
        self.assertEqual(command.call_count, 1)
        self.assertEqual(command.call_args.args[0][0], 'git')
        self.assertFalse((aws_config.gpu_trial_root() / 'trial/closure.export').exists())
        self.assertEqual(list((aws_config.gpu_trial_root() / 'trial').iterdir()), [aws_config.gpu_trial_root() / 'trial/prepare.log'])
        self.assertIn('held', (aws_config.gpu_trial_root() / 'trial/prepare.log').read_text())
        self.assertTrue((outside / 'keep').exists())

    def test_prepare_checks_hold_again_after_admission(self) -> None:
        with (mock.patch.object(trial, 'checked', return_value='a' * 40),
              mock.patch.object(trial, 'export_source'),
              mock.patch.object(trial, 'preflight', return_value={}),
              mock.patch.object(gate.BuildHoldWait, 'wait_until_free', side_effect=[None, GateRefused('held again')]),
              mock.patch.object(trial, 'preparation_place') as admission):
            with self.assertRaisesRegex(GateRefused, 'held again'):
                trial.prepare(self.root, 'HEAD', aws_config.gpu_trial_root() / 'trial')
        place = cast(mock.MagicMock, cast(mock.MagicMock, cast(mock.MagicMock, admission.return_value).__enter__).return_value)
        popen = cast(mock.MagicMock, place.popen)
        popen.assert_not_called()

    def test_prepare_uses_admitted_worker(self) -> None:
        folder = aws_config.gpu_trial_root() / 'trial'
        with (mock.patch.dict(os.environ, BUILDLOG_UNIT='tools', CLAUDE_SESSION_NAME='impl'),
              mock.patch.object(trial, 'checked', return_value='a' * 40),
              mock.patch.object(trial, 'export_source'),
              mock.patch.object(trial, 'preflight', return_value={'vulkaninfo': '/nix/store/fixture/bin/vulkaninfo'}),
              mock.patch.object(gate.BuildHoldWait, 'wait_until_free'),
              mock.patch.object(trial, 'preparation_place') as admission,
              redirect_stdout(StringIO())):
            place = cast(mock.MagicMock, cast(mock.MagicMock, cast(mock.MagicMock, admission.return_value).__enter__).return_value)
            popen = cast(mock.MagicMock, place.popen)
            wait = cast(mock.MagicMock, cast(mock.MagicMock, popen.return_value).wait)
            wait.return_value = 0
            trial.prepare(self.root, 'HEAD', folder)
        admission.assert_called_once()
        assert popen.call_args is not None
        argv = cast(list[str], popen.call_args.args[0])
        self.assertIn('--prepare-worker', argv)
        self.assertEqual(argv[-1], str(folder))
        self.assertNotIn('unit', gpu_trial_records.read_json(folder / 'request.json'))
        self.assertEqual(gpu_trial_records.read_json(folder / 'request.json')['commit'], 'a' * 40)
        self.assertEqual(gpu_trial_records.read_json(folder / 'request.json')['tools'],
                         {'vulkaninfo': '/nix/store/fixture/bin/vulkaninfo'})
        self.assertTrue((folder / 'prepare.log').exists())

    def test_prepare_worker_failure_keeps_only_log(self) -> None:
        folder = aws_config.gpu_trial_root() / 'trial'
        with (mock.patch.object(trial, 'checked', return_value='a' * 40),
              mock.patch.object(trial, 'export_source'),
              mock.patch.object(trial, 'preflight', return_value={}),
              mock.patch.object(gate.BuildHoldWait, 'wait_until_free'),
              mock.patch.object(trial, 'preparation_place') as admission):
            place = cast(mock.MagicMock, cast(mock.MagicMock, cast(mock.MagicMock, admission.return_value).__enter__).return_value)
            popen = cast(mock.MagicMock, place.popen)
            wait = cast(mock.MagicMock, cast(mock.MagicMock, popen.return_value).wait)
            wait.return_value = 1
            with self.assertRaisesRegex(GateRefused, 'exit 1'):
                trial.prepare(self.root, 'HEAD', folder)
        self.assertEqual(list(folder.iterdir()), [folder / 'prepare.log'])
        self.assertIn('exit 1', (folder / 'prepare.log').read_text())

    def test_prepare_failure_retains_failed_log_tails_before_cleanup(self) -> None:
        folder = aws_config.gpu_trial_root() / 'trial'

        def fail() -> int:
            for machine, status in (('setup-error', 96), ('test-failure', 100), ('passed', 0), ('interrupted', None)):
                run = folder / 'machines' / machine / '1'
                run.mkdir(parents=True)
                if status is not None:
                    trial.write_json(run / 'run.json', {'status': status})
                content = ''.join(f'{machine} line {number}\n' for number in range(250))
                _ = (run / 'nextest.log').write_text(content)
            return 1

        with (mock.patch.object(trial, 'checked', return_value='a' * 40),
              mock.patch.object(trial, 'export_source'),
              mock.patch.object(trial, 'preflight', return_value={}),
              mock.patch.object(gate.BuildHoldWait, 'wait_until_free'),
              mock.patch.object(trial, 'preparation_place') as admission):
            place = cast(mock.MagicMock, cast(mock.MagicMock, cast(mock.MagicMock, admission.return_value).__enter__).return_value)
            popen = cast(mock.MagicMock, place.popen)
            wait = cast(mock.MagicMock, cast(mock.MagicMock, popen.return_value).wait)
            wait.side_effect = fail
            with self.assertRaisesRegex(GateRefused, 'exit 1'):
                trial.prepare(self.root, 'HEAD', folder)
        self.assertEqual(list(folder.iterdir()), [folder / 'prepare.log'])
        diagnostic = (folder / 'prepare.log').read_text()
        self.assertNotIn('passed line', diagnostic)
        for machine in ('setup-error', 'test-failure', 'interrupted'):
            self.assertIn(f'machines/{machine}/1/nextest.log (last 200 lines)', diagnostic)
            lines = [line for line in diagnostic.splitlines() if line.startswith(machine + ' line ')]
            self.assertEqual(lines, [f'{machine} line {number}' for number in range(50, 250)])

    def test_failed_log_tail_accepts_short_logs_invalid_text_and_missing_status(self) -> None:
        run = self.root / 'machines/natedev/2'
        run.mkdir(parents=True)
        _ = (run / 'nextest.log').write_bytes(b'nextest setup error\ninvalid: \xff')
        _ = (run / 'run.json').write_text('invalid JSON')
        trial.append_failed_nextest_logs(self.root)
        diagnostic = (self.root / 'prepare.log').read_text()
        self.assertIn('machines/natedev/2/nextest.log', diagnostic)
        self.assertIn('nextest setup error\ninvalid: \ufffd', diagnostic)

    def test_nextest_tail_stops_at_the_byte_limit_on_a_large_log(self) -> None:
        limit = 131_071
        override_fixture_settings(conf.path('cloud_gate'), f'gpu_size_trial.nextest_log_tail_bytes={limit}\n')
        payload = b'outside the byte limit\n' + b'x' * (3 * limit) + b'\nfinal diagnostic\n'
        reader = LogReadProbe(payload)
        opened = mock.Mock(return_value=reader)
        tail = trial.nextest_log_tail(mock.Mock(spec=Path, open=opened))
        opened.assert_called_once_with('rb')
        sizes = reader.read_sizes
        self.assertEqual(sum(sizes), limit)
        self.assertTrue(all(0 < size <= trial.NEXTEST_LOG_TAIL_CHUNK_BYTES for size in sizes))
        offsets = reader.offsets
        self.assertEqual(min(offsets), len(payload) - limit)
        self.assertEqual(offsets, sorted(offsets, reverse=True))
        self.assertTrue(tail.endswith('\nfinal diagnostic\n'))
        self.assertNotIn('outside the byte limit', tail)

    def test_nextest_tail_stops_after_enough_lines_and_preserves_chunk_boundaries(self) -> None:
        for ending in ('', '\n'):
            with self.subTest(ending=ending):
                lines = [f'{number}: ' + 'x' * 1000 for number in range(500)]
                payload = ('\n'.join(lines) + ending).encode()
                reader = LogReadProbe(payload)
                tail = trial.nextest_log_tail(mock.Mock(spec=Path, open=mock.Mock(return_value=reader)))
                self.assertEqual(tail, '\n'.join(lines[-200:]) + ending)
                sizes = reader.read_sizes
                self.assertLess(sum(sizes), len(payload))
                self.assertGreater(len(sizes), 1)
        empty = self.root / 'empty.log'
        _ = empty.write_bytes(b'')
        self.assertEqual(trial.nextest_log_tail(empty), '')

    def test_preflight_refuses_missing_tools_before_any_hold_wait(self) -> None:
        for missing in ('git', 'nix', 'nix-store', 'python', 'sh', 'cargo', 'rustc',
                        'rustdoc', 'cargo-nextest', 'zstd', 'vulkaninfo', 'dev shell'):
            with self.subTest(missing=missing):
                def checked(argv: Sequence[str], _cwd: Path, *,
                            environment: Mapping[str, str] = os.environ, timeout: float | None = None) -> str:
                    _ = environment, timeout
                    if 'rev-parse' in argv:
                        return 'a' * 40
                    if missing == 'dev shell' and argv[:2] == ['nix', 'develop']:
                        raise subprocess.CalledProcessError(1, argv)
                    executable = sys.executable if missing == 'python' else missing
                    if executable in argv or (missing == 'vulkaninfo' and argv[-1] == '--summary'):
                        raise FileNotFoundError(executable)
                    if argv[-1] == 'nixpkgs#vulkan-tools':
                        return '/nix/store/fixture-vulkan-tools'
                    if 'command -v "$1"' in argv:
                        return argv[-1]
                    return 'fixture version'

                with (mock.patch.object(trial, 'checked', side_effect=checked),
                      mock.patch('shutil.which', side_effect=fake_tool_path),
                      mock.patch.object(trial, 'export_source', return_value=self.root),
                      mock.patch.object(gate.BuildHoldWait, 'wait_until_free') as hold,
                      mock.patch.object(trial, 'preparation_place') as admission):
                    with self.assertRaisesRegex(ValueError, missing):
                        trial.prepare(self.root, 'HEAD', aws_config.gpu_trial_root() / missing)
                hold.assert_not_called()
                admission.assert_not_called()
                self.assertEqual(list((aws_config.gpu_trial_root() / missing).iterdir()), [aws_config.gpu_trial_root() / missing / 'prepare.log'])

    def test_preflight_refuses_software_vulkan_and_command_timeout(self) -> None:
        for failure in ('software', 'timeout'):
            with self.subTest(failure=failure):
                expected_timeout = conf.read('aws_target').number('gpu_size_trial_preflight_timeout_s') + 1
                override_fixture_settings(conf.path('aws_target'),
                    f'gpu_size_trial_preflight_timeout_s={expected_timeout}')

                def checked(argv: Sequence[str], _cwd: Path, *,
                            environment: Mapping[str, str] = os.environ, timeout: float | None = None) -> str:
                    _ = environment
                    self.assertEqual(timeout, expected_timeout)
                    if argv[-1] == 'nixpkgs#vulkan-tools':
                        return '/nix/store/fixture-vulkan-tools'
                    if 'command -v "$1"' in argv:
                        return argv[-1]
                    if argv[-1] == '--summary':
                        if failure == 'timeout':
                            raise subprocess.TimeoutExpired(argv, expected_timeout)
                        return SOFTWARE
                    return 'fixture version'

                with (mock.patch.object(trial, 'checked', side_effect=checked),
                      mock.patch('shutil.which', side_effect=fake_tool_path)):
                    with self.assertRaisesRegex(ValueError, 'vulkaninfo'):
                        _ = trial.preflight(self.root, {})

    def test_preflight_refuses_a_rust_release_the_overlay_lacks_before_any_hold_wait(self) -> None:
        expected_timeout = conf.read('aws_target').number('gpu_size_trial_preflight_timeout_s')
        evaluations: list[tuple[str, ...]] = []
        for available in (True, False):
            with self.subTest(available=available):
                def checked(argv: Sequence[str], _cwd: Path, *, environment: Mapping[str, str] = os.environ,
                            timeout: float | None = None, capture_stderr: bool = False) -> str:
                    _ = environment
                    if 'rev-parse' in argv:
                        return 'a' * 40
                    if argv[-1] == 'nixpkgs#vulkan-tools':
                        return '/nix/store/fixture-vulkan-tools'
                    if 'command -v "$1"' in argv:
                        return argv[-1]
                    if argv[-1] == '--summary':
                        return HARDWARE
                    if argv[-1].endswith('in chosen.drvPath'):
                        evaluations.append(tuple(argv))
                        self.assertEqual(timeout, expected_timeout)
                        self.assertTrue(capture_stderr)
                        if available:
                            return '/nix/store/fixture-rust.drv'
                        raise subprocess.CalledProcessError(1, argv, output='', stderr=(
                            'error:\n       … while evaluating the attribute\n\n'
                            + '       error: Stable 1.100.1 is not available\n'))
                    return 'fixture version'

                with (mock.patch.object(trial, 'checked', side_effect=checked),
                      mock.patch('shutil.which', side_effect=fake_tool_path),
                      mock.patch.object(trial, 'export_source', return_value=self.root),
                      mock.patch.object(gate.BuildHoldWait, 'wait_until_free') as hold,
                      mock.patch.object(gate, 'gate_reservation') as admission):
                    if available:
                        self.assertEqual(trial.preflight(self.root, {})['nix'], 'nix')
                    else:
                        with self.assertRaisesRegex(
                                ValueError, '^GPU trial preflight failed for the Nix toolchain: '
                                            + 'error: Stable 1.100.1 is not available$'):
                            trial.prepare(self.root, 'HEAD', aws_config.gpu_trial_root() / 'release')
                hold.assert_not_called()
                admission.assert_not_called()
        self.assertEqual(len(evaluations), 2)
        self.assertEqual(evaluations[0][:5], ('nix', 'eval', '--impure', '--raw', '--expr'))
        self.assertIn('rust-toolchain.toml', evaluations[0][-1])
        self.assertIn('host.inputs.rust-overlay.overlays.default', evaluations[0][-1])

    def test_junit_config_preserves_groups_and_existing_options(self) -> None:
        original = '[profile.ci]\ndefault-filter="all()"\n[profile.ci.junit]\npath="old.xml"\nstore-success-output=true\n[test-groups.slow]\nmax-threads=1\n'
        parsed = gpu_trial_records.mapping(cast(object, tomllib.loads(trial.junit_config(original, self.root / 'new.xml'))))
        profile = gpu_trial_records.mapping(gpu_trial_records.mapping(parsed['profile'])['ci'])
        junit = gpu_trial_records.mapping(profile['junit'])
        self.assertEqual(junit['path'], str(self.root / 'new.xml'))
        self.assertTrue(junit['store-success-output'])
        self.assertIn('slow', gpu_trial_records.mapping(parsed['test-groups']))

    def test_inventory_excludes_ignored_and_filtered_tests(self) -> None:
        case = {'ignored': False, 'filter-match': {'status': 'matches'}}
        listed: dict[str, object] = {'rust-suites': {'fixture': {'testcases': {
            'kept': case, 'ignored': {**case, 'ignored': True},
            'filtered': {**case, 'filter-match': {'status': 'mismatch'}}}}}}
        self.assertEqual(trial.inventory(listed), [{'binary': 'fixture', 'test': 'kept'}])

    def test_archive_config_includes_shared_libraries_and_keeps_existing_includes(self) -> None:
        source = self.root / 'source'
        (source / '.config').mkdir(parents=True)
        target = self.root / 'custom-target'
        libraries = [target / 'debug/deps/libbevy_dylib-fixture.so', target / 'debug/build/native/out/libother.so.1']
        for path in libraries:
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_bytes(b'fixture shared library')
        _ = (libraries[0].parent / 'libfixture.rlib').write_bytes(b'fixture static library')
        (target / 'directory.so').mkdir()
        entries = [
            '',
            '[profile.default.archive]\ninclude = [{ path = "fixtures", relative-to = "target" }]\n',
            '[profile.ci.archive]\ninclude = [{ path = "fixtures", relative-to = "target" }]\n',
            '[[profile.ci.archive.include]]\npath = "fixtures"\nrelative-to = "target"\n',
            '[profile.ci.archive]\ninclude = [{ path = '
            + json.dumps(libraries[0].relative_to(target).as_posix()) + ', relative-to = "target" }]\n',
        ]
        for existing in entries:
            with self.subTest(existing=existing):
                original = '[profile.ci]\ndefault-filter="all()"\n' + existing
                path = source / '.config/nextest.toml'
                _ = path.write_text(original)
                result = gpu_trial_records.mapping(cast(object, tomllib.loads(trial.archive_config(source, target))))
                profile = gpu_trial_records.mapping(gpu_trial_records.mapping(result['profile'])[trial.ARCHIVE_PROFILE])
                self.assertEqual(profile['inherits'], 'ci')
                self.assertIn(str(profile['inherits']), gpu_trial_records.mapping(result['profile']))
                archive = gpu_trial_records.mapping(profile['archive'])
                includes = [gpu_trial_records.mapping(entry) for entry in cast(list[object], archive['include'])]
                paths = [str(entry['path']) for entry in includes]
                self.assertEqual(len(paths), len(set(paths)))
                self.assertTrue(all(path.relative_to(target).as_posix() in paths for path in libraries))
                self.assertFalse(any(path.endswith('.rlib') or path == 'directory.so' for path in paths))
                if 'fixtures' in existing:
                    self.assertIn({'path': 'fixtures', 'relative-to': 'target'}, includes)
                self.assertEqual(path.read_text(), original)

    def test_archive_validation_reports_the_missing_library(self) -> None:
        source = self.root / 'source'
        (source / '.config').mkdir(parents=True)
        _ = (source / '.config/nextest.toml').write_text('[profile.ci]\n')
        library = 'libbevy_dylib-fixture.so'

        def checked(argv: Sequence[str], _cwd: Path, *, environment: Mapping[str, str] = os.environ,
                    capture_stderr: bool = False) -> str:
            _ = environment
            if 'binaries-only' in argv:
                return json.dumps({'rust-build-meta': {'target-directory': str(self.root / 'target')}})
            if 'list' in argv:
                self.assertTrue(capture_stderr)
                raise subprocess.CalledProcessError(104, argv, stderr='error while loading shared libraries: ' + library)
            return ''

        with mock.patch.object(trial, 'checked', side_effect=checked):
            with self.assertRaisesRegex(ValueError, library):
                _ = trial.archive_tests(self.root, source, {}, ())

    def test_complete_prepare_and_comparison_use_fake_builds(self) -> None:
        for layout in ('legacy', 'build'):
            with self.subTest(layout=layout):
                self.check_complete_prepare_and_comparison(layout)

    def check_complete_prepare_and_comparison(self, layout: str) -> None:
        repo = self.root / (layout + '-repo')
        repo.mkdir()
        for name in ('Cargo.lock', 'flake.lock'):
            _ = (repo / name).write_text('fixture lock\n')
        (repo / '.config').mkdir()
        _ = (repo / '.config/nextest.toml').write_text('[profile.ci]\ndefault-filter="all()"\n')
        for args in (['init', '-q'], ['add', '.'], ['-c', 'user.name=Fixture', '-c',
                     'user.email=fixture@example.invalid', 'commit', '-qm', 'Fixture source']):
            _ = subprocess.run(['git', *args], cwd=repo, check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        commit = trial.checked(['git', 'rev-parse', 'HEAD'], repo)
        folder = aws_config.gpu_trial_root() / layout
        inputs = folder
        unit = self.root.resolve() / 'config/build/claude/.aws'
        outside = self.root / (layout + '-profile-target')
        outside.mkdir()
        _ = (outside / 'keep').write_text('fixture runtime data')
        def add_profile_links() -> None:
            for name in ('toolchain-profile', 'runtime-profile', 'runtime-profile-1-link', 'system-profile'):
                (folder / name).symlink_to(outside, target_is_directory=True)

        limits = trial.settings()
        cache = self.root / (layout + '-cargo')
        (cache / 'registry').mkdir(parents=True)
        _ = (cache / 'registry/dependency').write_text('cached source')
        _ = (cache / 'credentials.toml').write_text('private fixture token')
        commands: list[tuple[str, ...]] = []
        real_checked = trial.checked
        real_run = subprocess.run
        nix = '/nix/store/fixture-nix/bin/nix'
        nix_store = '/nix/store/fixture-nix/bin/nix-store'

        def tool_path(name: str, *, path: str | None = None) -> str:
            _ = path
            return {'nix': nix, 'nix-store': nix_store}.get(name, name)

        def checked(argv: Sequence[str], cwd: Path, *, environment: Mapping[str, str] = os.environ,
                    timeout: float | None = None, capture_stderr: bool = False) -> str:
            _ = timeout, capture_stderr
            commands.append(tuple(argv))
            if argv[0] in (nix, nix_store):
                argv = [Path(argv[0]).name, *argv[1:]]
            if argv[0] == 'git':
                with mock.patch.object(subprocess, 'run', real_run):
                    return real_checked(argv, cwd, environment=environment)
            if argv[:2] == ['nix', 'eval'] and argv[-1].endswith('in chosen.drvPath'):
                return '/nix/store/fixture-rust.drv'
            if argv[:2] == ['nix', 'eval']:
                self.assertTrue((folder / 'inventory.json').exists())
                return '/nix/store/fixture-nixpkgs'
            if argv[:2] == ['nix', 'print-dev-env']:
                return 'export LD_LIBRARY_PATH=/nix/store/fixture-runtime/lib'
            if argv[:2] == ['nix', 'build']:
                if argv[-1] == 'nixpkgs#vulkan-tools':
                    return '/nix/store/fixture-vulkan-tools'
                return '/nix/store/fixture-system' if 'gpu-trial.nix' in argv[-1] else '/nix/store/fixture-rust'
            if argv[0] == 'nix-store':
                return '\n'.join('/nix/store/' + character * 32 + '-fixture-' + name
                                 for character, name in (('a', 'system'), ('b', 'runtime'), ('c', 'rust')))
            if 'command -v "$1"' in argv:
                return argv[-1]
            if argv[0] == '/nix/store/fixture-rust/bin/cargo' and '--version' in argv:
                self.assertEqual(list(Path(environment['HOME']).iterdir()), [])
            if 'fetch' in argv:
                fresh = Path(environment['CARGO_HOME']) / 'registry'
                fresh.mkdir()
                _ = (fresh / 'dependency').write_text('fresh source')
            if argv[-2:] == ['/nix/store/fixture-vulkan-tools/bin/vulkaninfo', '--summary']:
                return HARDWARE + SOFTWARE
            if 'binaries-only' in argv:
                target = inputs / 'source/target'
                library = target / 'debug/deps/libbevy_dylib-fixture.so'
                library.parent.mkdir(parents=True)
                _ = library.write_bytes(b'fixture shared library')
                self.assertIn('--all-features', argv)
                return json.dumps({'rust-build-meta': {'target-directory': str(target)}})
            if 'archive' in argv:
                config = Path(argv[argv.index('--tool-config-file') + 1].split(':', 1)[1])
                self.assertIn('libbevy_dylib-fixture.so', config.read_text())
                self.assertIn('--all-features', argv)
                self.assertEqual(argv[argv.index('--config-file') + 1], str(inputs / 'source/.config/nextest.toml'))
                self.assertEqual(argv[argv.index('--profile') + 1], trial.ARCHIVE_PROFILE)
                _ = (inputs / 'hana-tests.tar.zst').write_bytes(b'fixture archive')
            if 'list' in argv:
                return json.dumps({'rust-suites': {'fixture': {'testcases': {'test': {
                    'ignored': False, 'filter-match': {'status': 'matches'}}}}}})
            return 'fixture version'

        def execute(argv: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            if argv[0] == 'git':
                return real_run(argv, cwd=cast(Path, kwargs['cwd']), stdout=cast(BinaryIO, kwargs['stdout']), check=True)
            if argv[0] == nix_store:
                _ = cast(BinaryIO, kwargs['stdout']).write(b'fixture closure')
            else:
                commands.append(tuple(argv))
                extraction = Path(argv[argv.index('--extract-to') + 1])
                self.assertTrue(extraction.is_dir())
                self.assertFalse((inputs / 'source/target').exists())
                if extraction.parent.name == '2':
                    self.assertFalse((extraction.parent.parent / '1/archive').exists())
                    self.assertFalse((extraction.parent.parent / '1/source').exists())
                _ = (extraction / 'binary').write_bytes(b'fixture extracted binary')
                environment = cast(dict[str, str], kwargs['env'])
                samples = Path(environment['GPU_TRIAL_SAMPLES'])
                samples.mkdir()
                trial.write_json(samples / 'test.json', {'binary': 'fixture', 'test': 'test',
                    **asdict(trial.TestSample(0, 1.2, 1024))})
                _ = (samples.parent / 'junit.xml').write_text('<testsuites/>')
                self.assertNotEqual(cast(Path, kwargs['cwd']), inputs / 'source')
            return subprocess.CompletedProcess(argv, 0, b'', b'')

        def start_worker(command: Sequence[str], **options: object) -> mock.Mock:
            nonlocal inputs
            self.assertEqual(options['stderr'], subprocess.STDOUT)
            worker_folder = Path(command[-1])
            request = gpu_trial_records.read_json(worker_folder / 'request.json')
            self.assertEqual(request['commit'], commit)
            inputs = unit / ('trial-' + worker_folder.name)
            add_profile_links()
            trial.prepare_worker(worker_folder)
            return mock.Mock(wait=mock.Mock(return_value=0))

        with (mock.patch.object(trial, 'checked', side_effect=checked),
              mock.patch.object(subprocess, 'run', side_effect=execute),
              mock.patch.object(trial, 'nix_accepts_public_path', return_value=False),
              mock.patch.object(trial, 'scan_toolchain_wrappers'),
              mock.patch('shutil.which', side_effect=tool_path),
              mock.patch.dict(os.environ, {'CARGO_HOME': str(cache)})):
            if layout == 'legacy':
                folder.mkdir(parents=True)
                add_profile_links()
                source = trial.export_source(repo, commit, folder)
                trial.write_json(folder / 'request.json', {'repo': str(repo), 'commit': commit,
                    'tools': trial.preflight(source, trial.trial_environment()),
                    'limits': {'spot_max_usd_per_hour': {key: str(value) for key, value in limits.spot_max_usd_per_hour.items()}}})
                trial.prepare_worker(folder)
            else:
                place = mock.Mock(popen=start_worker)
                with (mock.patch.object(trial, 'preparation_place', return_value=nullcontext(place)),
                      mock.patch.object(gate.BuildHoldWait, 'wait_until_free'), redirect_stdout(StringIO())):
                    trial.prepare(repo, commit, folder)
        manifest = gpu_trial_records.read_json(folder / 'manifest.json')
        prepared = trial.validate_prepared(folder)
        self.assertEqual(prepared.identity.inputs, inputs)
        if layout == 'build':
            self.assertFalse(inputs.is_relative_to(aws_config.gpu_trial_root()))
            self.assertFalse(trial.PREPARED_INPUT_NAMES & {path.name for path in folder.iterdir()})
            exports = list((unit / 'closure-cache').glob('*/closure.export'))
            export, = exports
            self.assertTrue(export.samefile(inputs / 'closure.export'))
        self.assertEqual(manifest['state'], 'prepared')
        self.assertTrue({path.name for path in folder.iterdir()} <= trial.PREPARED_NAMES)
        self.assertEqual((outside / 'keep').read_text(), 'fixture runtime data')
        for name in ('source', 'archive-nextest.toml', 'toolchain-probe-home',
                     'machines/natedev/1/archive', 'machines/natedev/2/archive'):
            self.assertFalse((folder / name).exists())
        self.assertEqual(manifest['commit'], commit)
        self.assertEqual(manifest['vulkan_tools'], '/nix/store/fixture-vulkan-tools')
        self.assertEqual(gpu_trial_records.read_json(folder / 'machines/natedev/machine.json')['adapters'], [
            {'type': 'PHYSICAL_DEVICE_TYPE_DISCRETE_GPU', 'name': 'Fixture GPU'},
            {'type': 'PHYSICAL_DEVICE_TYPE_CPU', 'name': 'llvmpipe'}])
        self.assertFalse(any(command[0] in ('nix', 'nix-store') for command in commands))
        self.assertEqual([command for command in commands if command[-1] == 'nixpkgs#vulkan-tools'], [
            (nix, 'build', '--no-link', '--print-out-paths', '--inputs-from', str(inputs / 'source'),
             'nixpkgs#vulkan-tools')])
        self.assertEqual([command for command in commands if command[-1] == '--summary'], [
            (nix, 'develop', '--no-write-lock-file', '.#default', '-c',
             '/nix/store/fixture-vulkan-tools/bin/vulkaninfo', '--summary')] * 3)
        hashes = gpu_trial_records.mapping(manifest['sha256'])
        self.assertEqual(hashes['closure.json'], trial.digest(folder / 'closure.json'))
        for name, value in hashes.items():
            self.assertEqual(trial.digest((inputs if name in trial.PREPARED_INPUT_NAMES else folder) / name), value)
        self.assertFalse((inputs / 'cargo-home/credentials.toml').exists())
        self.assertEqual((inputs / 'cargo-home/registry/dependency').read_text(), 'fresh source')
        self.assertFalse(any('rustup' in command or 'add-path' in command for command in commands))
        runs = [command for command in commands if 'run' in command]
        self.assertEqual(len(runs), 2)
        self.assertTrue(all(command[command.index('--retries') + 1] == '0' for command in runs))
        candidate = next(iter(limits.spot_max_usd_per_hour))
        machine = folder / 'machines' / candidate
        _ = shutil.copytree(folder / 'machines/natedev', machine)
        report = trial.compare(folder)
        self.assertIn('| same |', report)
        self.assertIn('| incomplete |', report)
        self.assertIn('largest single process', report)
        sample = machine / '2/samples/test.json'
        row = gpu_trial_records.read_json(sample)
        row['status'] = 1
        trial.write_json(sample, row)
        self.assertIn('| flaky |', trial.compare(folder))
        baseline_sample = folder / 'machines/natedev/2/samples/test.json'
        trial.write_json(baseline_sample, row)
        self.assertIn('| inconclusive |', trial.compare(folder))
        baseline_sample.unlink()
        self.assertNotIn('| same |', trial.compare(folder))
        self.assertIn('0 / missing', trial.compare(folder))
        (machine / 'machine.json').unlink()
        self.assertIn('| incomplete |', trial.compare(folder))
        trial.remove_run_inputs(folder, 1, prepared.identity)
        self.assertEqual(gpu_trial_records.read_json(folder / 'inputs-removed.json'), {'at': 1})
        if layout == 'legacy':
            self.assertFalse(trial.PREPARED_INPUT_NAMES & {path.name for path in inputs.iterdir()})
        else:
            self.assertFalse(inputs.exists())

    def test_toolchain_wrapper_has_no_home_dependency_and_uses_empty_home(self) -> None:
        toolchain = self.root / 'toolchain'
        (toolchain / 'bin').mkdir(parents=True)
        cargo = toolchain / 'bin/cargo'
        _ = cargo.write_text('#!/bin/sh\nprintf "cargo fixture-version\\n"\n')
        cargo.chmod(0o700)
        trial.scan_toolchain_wrappers(toolchain)
        empty = self.root / 'empty-home'
        empty.mkdir()
        result = trial.checked([str(cargo), '--version'], self.root,
                               environment={**os.environ, 'HOME': str(empty)})
        self.assertEqual(result, 'cargo fixture-version')
        self.assertEqual(list(empty.iterdir()), [])
        _ = cargo.write_text('#!/bin/sh\nexec /home/fixture/.cargo/bin/cargo-tile-capture "$@"\n')
        with self.assertRaisesRegex(ValueError, 'depends on a user home'):
            trial.scan_toolchain_wrappers(toolchain)

    def test_bad_measurements_are_incomplete(self) -> None:
        run = self.root / 'run'
        (run / 'samples').mkdir(parents=True)
        trial.write_json(run / 'run.json', {'status': 0})
        _ = (run / 'junit.xml').write_text('<testsuites/>')
        for value in (float('nan'), -1, True):
            trial.write_json(run / 'samples/test.json', {'binary': 'fixture', 'test': 'test',
                'status': 0, 'wall_s': value, 'largest_process_peak_rss_kib': 123})
            self.assertEqual(trial.read_run(run), {})


@final
class FakeGpuAws:
    def __init__(self, manifest: dict[str, object], types: Sequence[str], region: str) -> None:
        self.manifest = manifest
        self.types = tuple(types)
        self.region = region
        self.now = 1768478400.0
        self.quotas: dict[str, int] = {region: largest_gate_vcpus(tuple(trial.settings().spot_max_usd_per_hour))}
        self.quota_timeouts: set[str] = set()
        self.quota_reads: list[tuple[str, str]] = []
        self.missing: set[str] = set()
        self.expensive: set[str] = set()
        self.fail_price_read = False
        self.refused_upload = ''
        self.refused_upload_keys: list[str] = []
        self.live_prices: dict[tuple[str, str], Decimal] = {}
        self.zone_prices: dict[tuple[str, str], dict[str, Decimal]] = {}
        self.subnet_zones: dict[str, str] = {}
        self.used_types: dict[str, tuple[str, ...]] = {}
        self.pending_types: dict[str, tuple[str, ...]] = {}
        self.spot_cpu_options: dict[str, dict[str, int]] = {}
        self.spot_default_vcpus: dict[str, int] = {}
        self.denied_instance_type_regions: set[str] = set()
        self.instance_type_reads: list[tuple[str, tuple[str, ...]]] = []
        self.nextest_status = 'complete'
        self.nextest_exit = 0
        self.nextest_stdout = NEXTEST_PASSED
        self.nextest_stderr = NEXTEST_PLAN
        self.archive_run_evidence: dict[str, object] = {}
        self.launch_timeout = False
        self.launch_seconds = 60
        self.launch_time: str | None = None
        self.launch_state: ledger.InstanceState | None = None
        self.described_launch_times: list[str | None] = []
        self.launch_error = ''
        self.launch_errors: dict[tuple[str, str] | tuple[str, str, str], str] = {}
        self.launch_attempt_limit = ''
        self.lose_nextest_result = False
        self.silent_nextest_box = False
        self.nextest_start_failure: str | None = None
        self.fail_progress_read = False
        self.bad_nextest_identity = False
        self.on_launch: Callable[[str], None] = lambda _attempt: None
        self.on_progress_list: Callable[[str], None] = lambda _key: None
        self.on_progress_download: Callable[[str], None] = lambda _key: None
        self.on_instance_read: Callable[[str, str], None] = lambda _region, _instance: None
        self.state_reason: dict[str, str] = {}
        self.events: list[str] = []
        self.discoveries: list[int] = []
        self.objects: dict[str, bytes] = {}
        self.allow_regional_buckets = False
        self.report_bucket_created_elsewhere = False
        self.concurrent_bucket_create = False
        self.bucket_policy_errors: set[str] = set()
        self.regional_buckets: dict[str, str] = {}
        self.regional_objects: dict[str, dict[str, bytes]] = {}
        self.bucket_setup: dict[str, dict[str, object]] = {}
        self.object_headers: dict[tuple[str, str], dict[str, object]] = {}
        self.copy_parts: dict[int, bytes] = {}
        self.copies: list[tuple[str, str, str]] = []
        self.on_copy_start: Callable[[str, str], None] | None = None
        self.on_copy_abort: Callable[[], None] | None = None
        self.on_missing_head: Callable[[str], None] = lambda _key: None
        self.refuse_copy_create = False
        self.fail_copy_part = 0
        self.stop_after_copy = False
        self.fail_put = False
        self.fail_head_suffix = ''
        self.put_locations: list[tuple[str, str, str]] = []
        self.expirations: dict[str, str] = {}
        self.modified_at: dict[str, str] = {}
        self.put_keys: list[str] = []
        self.on_put: Callable[[str], None] | None = None
        self.put_times_out = False
        self.put_seconds = 0
        self.refuse_manifest_upload = False
        self.nextest_sizes: dict[str, int] = {}
        self.on_put_path: Callable[[Path], None] | None = None
        self.session_token = ''
        self.instances: dict[str, str] = {}
        self.launch_requests: list[tuple[str, str, str, str]] = []
        self.launches: list[dict[str, object]] = []
        self.fail_result = False
        self.interrupt_result_download = False
        self.interrupted_result_targets: list[Path] = []
        self.result_list_error = ''
        self.result_missing_codes: list[str] = []
        self.unconfirmed = False

    def clock(self) -> float:
        return self.now

    def pause(self, seconds: float) -> None:
        self.now += max(1, seconds)

    def report_progress(self, attempt: str) -> None:
        line = self.nextest_start_failure
        key = f'artifacts/gpu-size-trial/{attempt}/progress.json'
        self.objects[key] = json.dumps({'step': 'boot' if line is None else 'start failed',
                                        'at': int(self.now), 'line': line or ''}).encode()

    def archive_result(self, attempt: str, size: int, minutes: float, upload_error: str) -> bytes:
        trial_id = ledger.text(self.manifest, 'trial')
        return json.dumps({'status': 'complete', 'nextest': {'attempt': attempt, 'exit_code': int(bool(upload_error)),
            'stdout': '', 'stderr': '', 'commit': self.manifest['commit'], 'tree': self.manifest['tree'],
            'archive': {'archive_bytes': size, 'archive_minutes': minutes,
                        'archive_s3_key': f'requests/gpu-size-trial/{trial_id}/{attempt}/hana-tests.tar.zst',
                        'archive_region': self.region, 'archive_upload_error': upload_error}}}).encode()

    def results(self, attempt: str, size: str) -> None:
        if 'hana_nextest' in self.manifest:
            if not self.lose_nextest_result:
                prefix = trial.GPU_TRIAL_ARTIFACT_PREFIX + attempt + '/'
                fields: dict[str, object] = {
                    'status': self.nextest_status, 'nextest': {'attempt': attempt, 'exit_code': self.nextest_exit,
                        'commit': 'wrong' if self.bad_nextest_identity else self.manifest['commit'],
                        'tree': self.manifest['tree'], 'stdout': self.nextest_stdout, 'stderr': self.nextest_stderr,
                        **({'archive_run': self.archive_run_evidence} if self.archive_run_evidence else {})}}
                if self.nextest_sizes:
                    fields['sizes_follow'] = True
                    self.objects[prefix + 'sizes.json'] = json.dumps(self.nextest_sizes).encode()
                self.objects[prefix + 'finished.json'] = json.dumps(fields).encode()
            return
        for number in (1, 2):
            payloads = {'machine.json': {'commit': self.manifest['commit'],
                                        'archive_sha256': gpu_trial_records.mapping(self.manifest['sha256'])['hana-tests.tar.zst']},
                        str(number) + '/run.json': {'status': 0},
                        str(number) + '/samples/test.json': {'binary': 'fixture', 'test': 'test',
                            **asdict(trial.TestSample(0, 1.0, 4096))}}
            output = BytesIO()
            with tarfile.open(fileobj=output, mode='w:gz') as archive:
                files = {name: json.dumps(value).encode() for name, value in payloads.items()}
                files.update({'vulkan.txt': HARDWARE.encode(), str(number) + '/junit.xml': b'<testsuites/>'})
                for name, data in files.items():
                    entry = tarfile.TarInfo('machines/' + size + '/' + name)
                    entry.size = len(data)
                    archive.addfile(entry, BytesIO(data))
            self.objects['artifacts/gpu-size-trial/' + attempt + '/result-' + str(number) + '.tar.gz'] = output.getvalue()
        self.objects['artifacts/gpu-size-trial/' + attempt + '/finished.json'] = b'{"status":"complete"}'

    def execute(self, arguments: Sequence[str], *, capture_output: bool, text: bool,
                timeout: float, check: bool, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        del capture_output, text, check
        if arguments[0] != 'aws' and arguments[0] != 'https':
            raise AssertionError('Unexpected external command: ' + str(arguments))
        offset = arguments.index('--region')
        region, service, operation = arguments[offset + 1:offset + 4]
        bucket = arguments[arguments.index('--bucket') + 1] if '--bucket' in arguments else ''
        objects = self.regional_objects.get(bucket, self.objects)
        self.events.append(operation)
        if operation == self.refused_upload:
            self.refused_upload_keys.append(arguments[arguments.index('--key') + 1])
            aws_operation = ''.join(part.capitalize() for part in operation.split('-'))
            return subprocess.CompletedProcess(arguments, 1, '',
                f'An error occurred (AccessDenied) when calling the {aws_operation} operation: fixture')
        reply: dict[str, object]
        if operation == 'get-service-quota':
            self.events[-1] += ':' + region
            self.quota_reads.append((region, arguments[arguments.index('--quota-code') + 1]))
            if region in self.quota_timeouts:
                raise subprocess.TimeoutExpired(arguments, timeout=5)
            reply = {'Quota': {'Value': self.quotas.get(region, 0)}}
        elif operation == 'describe-instance-type-offerings':
            size = arguments[arguments.index('--filters') + 1].split('Values=')[1]
            zones = tuple(self.zone_prices.get((region, size), {})) or (region + 'a',)
            reply = {'InstanceTypeOfferings': [] if size in self.missing else [
                {'InstanceType': size, 'Location': zone} for zone in zones]}
        elif operation == 'describe-instance-types':
            sizes = tuple(arguments[arguments.index('--instance-types') + 1:arguments.index('--output')])
            self.instance_type_reads.append((region, sizes))
            if region in self.denied_instance_type_regions:
                return subprocess.CompletedProcess(arguments, 255, '',
                    'An error occurred (UnauthorizedOperation) when calling the DescribeInstanceTypes operation: fixture')
            reply = {'InstanceTypes': [
                {'InstanceType': size, 'VCpuInfo': {'DefaultVCpus': self.spot_default_vcpus[size]}}
                for size in sizes if size in self.spot_default_vcpus]}
        elif operation == 'describe-spot-price-history':
            if self.fail_price_read:
                return subprocess.CompletedProcess(arguments, 1, '',
                    'An error occurred (InternalError) when calling the DescribeSpotPriceHistory operation: fixture')
            size = arguments[arguments.index('--instance-types') + 1]
            prices = self.zone_prices.get((region, size))
            if prices is None:
                price = self.live_prices.get((region, size))
                if price is None:
                    maximum = trial.settings().spot_max_usd_per_hour[size]
                    price = maximum * (2 if size in self.expensive else Decimal('0.5'))
                prices = {region + 'a': price}
            reply = {'SpotPriceHistory': [{'InstanceType': size, 'AvailabilityZone': zone,
                'SpotPrice': str(price), 'Timestamp': datetime.fromtimestamp(self.now, UTC).isoformat()}
                for zone, price in prices.items()]}
        elif service == 'sts' and operation == 'get-caller-identity':
            reply = {'Account': '123456789012'}
        elif operation == 'head-bucket':
            if bucket not in self.regional_buckets or self.concurrent_bucket_create:
                return subprocess.CompletedProcess(arguments, 1, '',
                    'An error occurred (404) when calling the HeadBucket operation: Not Found')
            reply = {'BucketRegion': self.regional_buckets[bucket]}
        elif operation == 'create-bucket':
            if not self.allow_regional_buckets:
                return subprocess.CompletedProcess(arguments, 1, '',
                    'An error occurred (AccessDenied) when calling the CreateBucket operation: fixture')
            if self.concurrent_bucket_create and bucket in self.regional_buckets:
                self.concurrent_bucket_create = False
                return subprocess.CompletedProcess(arguments, 1, '',
                    'An error occurred (BucketAlreadyOwnedByYou) when calling the CreateBucket operation: fixture')
            configuration = ledger.mapping(cast(object, json.loads(arguments[arguments.index('--create-bucket-configuration') + 1])))
            self.regional_buckets[bucket] = str(configuration.get('LocationConstraint', 'us-east-1'))
            self.regional_objects[bucket] = {}
            self.bucket_setup[bucket] = {'put-bucket-tagging': {'TagSet': configuration['Tags']}}
            if self.report_bucket_created_elsewhere:
                return subprocess.CompletedProcess(arguments, 1, '',
                    'An error occurred (BucketAlreadyOwnedByYou) when calling the CreateBucket operation: fixture')
            reply = {}
        elif operation == 'get-bucket-tagging':
            if 'put-bucket-tagging' not in self.bucket_setup[bucket]:
                return subprocess.CompletedProcess(arguments, 1, '',
                    'An error occurred (NoSuchTagSet) when calling the GetBucketTagging operation: fixture')
            reply = ledger.mapping(self.bucket_setup[bucket]['put-bucket-tagging'])
        elif operation in ('put-bucket-tagging', 'put-public-access-block', 'put-bucket-encryption',
                           'put-bucket-lifecycle-configuration', 'put-bucket-policy'):
            if operation == 'put-bucket-policy' and region in self.bucket_policy_errors:
                return subprocess.CompletedProcess(arguments, 1, '',
                    'An error occurred (SlowDown) when calling the PutBucketPolicy operation: fixture')
            request = arguments[arguments.index('--expected-bucket-owner') + 3]
            self.bucket_setup[bucket][operation] = cast(object, json.loads(request))
            reply = {}
        elif service == 's3' and operation == 'cp':
            self.objects[arguments[8].split('/', 3)[3]] = b'fixture large upload'
            reply = {}
        elif operation == 'put-object':
            if self.fail_put:
                return subprocess.CompletedProcess(arguments, 1, '',
                    'An error occurred (SlowDown) when calling the PutObject operation: fixture')
            key = arguments[arguments.index('--key') + 1]
            if self.refuse_manifest_upload and key.endswith('/manifest.json'):
                return subprocess.CompletedProcess(arguments, 1, '',
                    'An error occurred (AccessDenied) when calling the PutObject operation: fixture')
            if self.put_times_out or timeout < self.put_seconds:
                self.pause(timeout)
                raise subprocess.TimeoutExpired(arguments, timeout)
            if self.put_seconds:
                self.pause(self.put_seconds)
            path = Path(arguments[arguments.index('--body') + 1])
            if self.on_put_path is not None:
                self.on_put_path(path)
            objects[key] = path.read_bytes()
            self.put_keys.append(key)
            self.put_locations.append((region, bucket, key))
            if self.on_put is not None:
                self.on_put(key)
            reply = {}
        elif operation == 'create-multipart-upload' and '--checksum-algorithm' not in arguments:
            key = arguments[arguments.index('--key') + 1]
            self.events[-1] += ':' + key
            reply = {'UploadId': 'fixture+/='}
        elif operation == 'head-object':
            key = arguments[arguments.index('--key') + 1]
            if self.fail_head_suffix and key.endswith(self.fail_head_suffix):
                return subprocess.CompletedProcess(arguments, 1, '',
                    'An error occurred (SlowDown) when calling the HeadObject operation: fixture')
            if key not in objects:
                self.on_missing_head(key)
                return subprocess.CompletedProcess(arguments, 1, '',
                    'An error occurred (403) when calling the HeadObject operation: Forbidden')
            reply = {'ContentLength': len(objects[key]), 'ETag': hashlib.sha256(objects[key]).hexdigest(),
                     **self.object_headers.get((bucket, key), {})}
            if key in self.expirations:
                reply['Expiration'] = self.expirations[key]
            if key in self.modified_at:
                reply['LastModified'] = self.modified_at[key]
        elif operation == 'create-multipart-upload':
            key = arguments[arguments.index('--key') + 1]
            if self.on_copy_start is not None:
                self.on_copy_start(bucket, key)
            if self.refuse_copy_create:
                return subprocess.CompletedProcess(arguments, 1, '',
                    'An error occurred (AccessDenied) when calling the CreateMultipartUpload operation: fixture')
            self.object_headers[bucket, key] = {'Metadata': cast(object, json.loads(arguments[arguments.index('--metadata') + 1]))}
            self.copy_parts.clear()
            reply = {'UploadId': 'fixture-copy'}
        elif operation == 'upload-part-copy':
            source, key = arguments[arguments.index('--copy-source') + 1].split('/', 1)
            data = self.regional_objects.get(source, self.objects)[key]
            if '--copy-source-range' in arguments:
                first, last = arguments[arguments.index('--copy-source-range') + 1].removeprefix('bytes=').split('-')
                data = data[int(first):int(last) + 1]
            number = int(arguments[arguments.index('--part-number') + 1])
            self.copy_parts[number] = data
            self.copies.append((source, bucket, key))
            if number == self.fail_copy_part:
                raise subprocess.TimeoutExpired(arguments, timeout=5)
            digest = hashlib.sha256(data)
            reply = {'CopyPartResult': {'ETag': digest.hexdigest(),
                                        'LastModified': datetime.fromtimestamp(self.now, UTC).isoformat(),
                                        'ChecksumSHA256': base64.b64encode(digest.digest()).decode()}}
        elif operation == 'complete-multipart-upload':
            key = arguments[arguments.index('--key') + 1]
            data = [self.copy_parts[number] for number in sorted(self.copy_parts)]
            objects[key] = b''.join(data)
            checksum = hashlib.sha256(b''.join(hashlib.sha256(part).digest() for part in data))
            self.object_headers[bucket, key]['ChecksumSHA256'] = base64.b64encode(checksum.digest()).decode() + f'-{len(data)}'
            if self.stop_after_copy:
                raise KeyboardInterrupt('The fixture stops after S3 completes the copy')
            reply = {}
        elif operation == 'abort-multipart-upload':
            self.copy_parts.clear()
            if self.on_copy_abort is not None:
                self.on_copy_abort()
            reply = {}
        elif operation == 'list-objects-v2':
            prefix = arguments[arguments.index('--prefix') + 1]
            self.events[-1] += ':' + prefix.rsplit('/', 1)[-1]
            if prefix.startswith('requests/'):
                return subprocess.CompletedProcess(arguments, 1, '',
                    'An error occurred (AccessDenied) when calling the ListObjectsV2 operation: fixture')
            if self.result_list_error and prefix.startswith(trial.GPU_TRIAL_ARTIFACT_PREFIX):
                return subprocess.CompletedProcess(arguments, 1, '',
                    f'An error occurred ({self.result_list_error}) when calling the ListObjectsV2 operation: fixture')
            reply = {'Contents': [{'Key': key} for key in sorted(self.objects) if key.startswith(prefix)][:1]}
            if prefix.endswith('/progress.json'):
                self.on_progress_list(prefix)
        elif operation == 'get-object':
            key = arguments[arguments.index('--key') + 1]
            if key.endswith('/progress.json'):
                fail_read = self.fail_progress_read
            elif key.startswith(trial.GPU_TRIAL_REQUEST_PREFIX):
                fail_read = False
            else:
                fail_read = self.fail_result
                self.fail_result = False
            if fail_read:
                return subprocess.CompletedProcess(arguments, 1, '',
                    'An error occurred (AccessDenied) when calling the GetObject operation: fixture')
            self.events[-1] += ':' + key.rsplit('/', 1)[-1]
            if self.result_missing_codes and key.endswith('/finished.json'):
                code = self.result_missing_codes.pop(0)
                return subprocess.CompletedProcess(arguments, 1, '',
                    f'aws: [ERROR]: An error occurred ({code}) when calling the GetObject operation: Not Found')
            if key.endswith('/progress.json'):
                self.on_progress_download(key)
            if key not in objects:
                code = 'NoSuchKey' if key.endswith('/progress.json') else '403'
                return subprocess.CompletedProcess(arguments, 1, '',
                    f'An error occurred ({code}) when calling the GetObject operation: fixture')
            target = Path(arguments[arguments.index('--key') + 2])
            if self.interrupt_result_download and key.endswith('/finished.json'):
                self.interrupted_result_targets.append(target)
                _ = target.write_bytes(objects[key][:10])
                return subprocess.CompletedProcess(arguments, 1, '',
                    'An error occurred (AccessDenied) when calling the GetObject operation: interrupted transfer')
            _ = target.write_bytes(objects[key])
            reply = {}
        elif operation == 'export-credentials' and service == 'configure':
            reply = {'AccessKeyId': 'ASIAFIXTUREKEY000000', 'SecretAccessKey': 'fixture-secret',
                     'SessionToken': self.session_token}
        elif operation == 'run-instances':
            self.launch_attempt_limit = (env or {}).get('AWS_MAX_ATTEMPTS', '')
            if self.launch_timeout:
                raise subprocess.TimeoutExpired(arguments, 5)
            launch = gpu_trial_records.mapping(cast(object, json.loads(arguments[arguments.index('--cli-input-json') + 1])))
            size = str(launch['InstanceType'])
            attempt = ledger.text(launch, 'ClientToken')
            network, = ledger.rows(launch, 'NetworkInterfaces')
            zone = self.subnet_zones.get(ledger.text(network, 'SubnetId'), region + 'a')
            self.launch_requests.append((region, size, zone, attempt))
            error = self.launch_errors.get((region, size, zone), self.launch_errors.get((region, size), self.launch_error))
            if error:
                return subprocess.CompletedProcess(arguments, 1, '', error)
            if any(state != 'terminated' for state in self.instances.values()):
                raise AssertionError('The next box started before confirmed termination')
            nextest = 'hana_nextest' in self.manifest
            if (nextest and not self.silent_nextest_box) or (not nextest and self.nextest_start_failure is not None):
                self.report_progress(attempt)
            self.on_launch(attempt)
            self.launches.append(launch)
            self.events[-1] += ':' + size
            instance = 'i-fixture-' + str(len(self.launches))
            self.instances[instance] = 'running'
            if nextest or self.nextest_start_failure is None:
                self.results(attempt, size)
            launched: dict[str, object] = {'InstanceId': instance, 'InstanceType': size,
                                          'Placement': {'AvailabilityZone': zone}}
            if self.launch_time is not None:
                launched['LaunchTime'] = self.launch_time
            if self.launch_state is not None:
                launched['State'] = {'Name': self.launch_state}
            reply = {'Instances': [launched]}
            self.now += self.launch_seconds
        elif operation == 'terminate-instances':
            for instance in arguments[arguments.index('--instance-ids') + 1:arguments.index('--output')]:
                if not self.unconfirmed:
                    self.instances[instance] = 'terminated'
            reply = {}
        elif operation == 'describe-instances':
            spot_usage = 'Name=instance-lifecycle,Values=spot' in arguments
            if not spot_usage:
                self.discoveries.append(len(self.events) - 1)
            if spot_usage:
                reply = {'Reservations': [{'Instances': [
                    {'InstanceId': f'fixture-{state}-{index}', 'InstanceType': size, 'State': {'Name': state},
                     **({'CpuOptions': self.spot_cpu_options[size]} if size in self.spot_cpu_options else {})}
                    for state, sizes in (('pending', self.pending_types.get(region, ())),
                                         ('running', self.used_types.get(region, ())))
                    if any(arg.startswith('Name=instance-state-name,Values=')
                           and state in arg.partition('Values=')[2].split(',') for arg in arguments)
                    for index, size in enumerate(sizes)]}]}
            elif '--filters' in arguments:
                reply = {'Reservations': []}
            else:
                ids = arguments[arguments.index('--instance-ids') + 1:arguments.index('--output')]
                instances: list[dict[str, object]] = []
                for instance in ids:
                    self.on_instance_read(region, instance)
                    row: dict[str, object] = {'InstanceId': instance, 'State': {'Name': self.instances[instance]},
                                              'StateReason': self.state_reason}
                    if self.described_launch_times and (launch_time := self.described_launch_times.pop(0)) is not None:
                        row['LaunchTime'] = launch_time
                    instances.append(row)
                reply = {'Reservations': [{'Instances': instances}]}
        else:
            raise AssertionError('Unexpected AWS command: ' + str(arguments))
        return subprocess.CompletedProcess(arguments, 0, json.dumps(reply), '')


class TransferWaitLog(StringIO):
    def __init__(self, waits: dict[str, Event]) -> None:
        super().__init__()
        self.waits: dict[str, Event] = waits

    @override
    def flush(self) -> None:
        line = self.getvalue().rstrip('\n').rpartition('\n')[2]
        for marker, event in self.waits.items():
            if marker in line:
                event.set()


class GpuOnlineTests(CostFixture):
    folder: Path = Path()
    book: ledger.CostLedger = ledger.CostLedger(Path())
    fake: FakeGpuAws = cast(FakeGpuAws, object())
    worker: trial.GpuTrialWorker = cast(trial.GpuTrialWorker, object())
    deployment: dict[str, object] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        override_fixture_settings(conf.path('cloud_gate'), """spot_candidate_regions=us-east-1 us-east-2 us-west-2
test_machines=g4dn.2xlarge gpu 8, g6.2xlarge gpu 8
machines=c7a.4xlarge cpu 16
hana_gpu_spot_max_usd_per_hour={"g4dn.2xlarge":0.75,"g6.2xlarge":0.98,"g6.4xlarge":0.98}
# whole: 1..
hana_gpu_capacity_retry_s=60
hana_cpu_spot_max_usd_per_hour={"c7a.4xlarge":0.25}
hana_gpu_lifetime_minutes=90
gpu_size_trial_limit_usd=6
# whole: 1..60
gpu_size_trial_result_poll_s=10
# whole: 10..600
gpu_size_trial.progress_seconds=60
# whole: 1..60
gpu_size_trial.boot_report_minutes=10
# range: 0..1
gpu_size_trial_s3_list_usd_per_1000=0.005
gpu_size_trial_gp3_usd_per_gib_month_by_region={}
gpu_size_trial_root_gib=100
expiry_schedule_minutes=1
expiry_timeout_s=30
gpu_size_trial_lifetime_minutes=60
""")
        override_fixture_settings(conf.path('build_targets'), 'cap.hana-gpu.hana.gpu_tests=0.98')
        override_fixture_settings(conf.path('cloud_gate'), '# range: 0.001..\ngpu_size_trial_gp3_usd_per_gib_month=0.08\n')
        self.costs({'ipv4_usd_per_month': '3.65'})
        candidates = conf.read('cloud_gate').words('spot_candidate_regions')
        region = candidates[0]
        self.folder = aws_config.gpu_trial_root() / 'stable-fixture-trial'
        self.folder.mkdir(parents=True)
        limits = trial.settings()
        prices = limits.spot_max_usd_per_hour
        for name in ('source.tar', 'runtime.env', 'gpu-trial.nix', 'closure.json', 'request.json', 'gpu_trial_wrapper.py',
                     'hana-tests.tar.zst', 'closure.export'):
            _ = (self.folder / name).write_text('fixture ' + name)
        trial.write_json(self.folder / 'closure.json', {'roots': ['/nix/store/fixture-system']})
        (self.folder / 'cargo-home').mkdir()
        trial.write_json(self.folder / 'inventory.json', {'tests': [{'binary': 'fixture', 'test': 'test'}]})
        manifest: dict[str, object] = {'schema': 2, 'toolchain_source': 'nix', 'state': 'prepared', 'trial': self.folder.name, 'commit': 'a' * 40,
            'system': '/nix/store/fixture-system', 'toolchain': '/nix/store/fixture-rust',
            'limits': {'limit_usd': str(limits.limit_usd), 'spot_max_usd_per_hour': {key: str(value) for key, value in prices.items()}},
            'sha256': {name: trial.digest(path) for path in self.folder.iterdir() if path.is_file()
                       for name in (path.name,)}}
        trial.write_json(self.folder / 'manifest.json', manifest)
        self.fake = FakeGpuAws(manifest, tuple(prices), region)
        launch_times = trial.GpuLaunchTimeRecorder()
        api = AwsCli('fixture-scaler', 'us-east-1', 5, trial.gpu_aws_executor(self.fake.execute, launch_times))
        self.book = ledger.CostLedger(self.state)
        self.book.record_inventory(ledger.ResourceInventory(int(self.fake.now) - 1, (), 'fixture', builder_removed=True))
        gates = cloud_gate.GateWorker(api, self.book, self.settings, self.folder / 'sidecar',
                                     clock=self.fake.clock, pause=self.fake.pause)

        def read_object(bucket: str, key: str, target: Path, region: str) -> None:
            _ = api.execute(['https', '--profile', api.profile, '--region', region, 's3api', 'get-object',
                             '--bucket', bucket, '--key', key, str(target)],
                            capture_output=True, text=True, timeout=api.timeout_s, check=False)

        _ = self.enterContext(mock.patch.object(gates.artifacts, '_download', side_effect=read_object))
        _ = self.enterContext(mock.patch.object(gates, 'charges'))
        _ = self.enterContext(mock.patch.object(gates, 'start_reconcile', return_value=None))
        self.worker = trial.GpuTrialWorker(gates, launch_times)
        self.deployment = {'bucket': 'fixture-bucket', 'deployment_id': 'fixture-deployment', 'regions': [
            {'region': candidate, 'template': 'lt-fixture', 'version': '1', 'image': 'ami-nixos',
             'security_group': 'sg-fixture', 'subnets': [{'id': 'subnet-fixture', 'zone': candidate + 'a'}]}
            for candidate in candidates], 'gpu_instance_types': ['g4dn.2xlarge', 'g6.2xlarge', 'g6.4xlarge'],
            'instance_types': ['c7a.4xlarge']}
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(self.state),
            'BUILD_TARGETS_STATE_DIR': str(self.root / 'targets')})))
        install_gpu_route_fixture(self.root / 'targets', self.deployment)

    def execute(self) -> None:
        with redirect_stdout(StringIO()):
            self.worker.execute(self.folder, self.deployment)

    def test_input_bucket_created_during_setup_is_checked_and_reused(self) -> None:
        home = trial.GpuTrialBucket('fixture-bucket', self.fake.region)
        region = 'eu-central-1'
        self.fake.allow_regional_buckets = True
        self.fake.report_bucket_created_elsewhere = True

        bucket = self.worker.prepare_input_bucket(home, 'fixture-deployment', region, trial=self.folder.name)

        self.assertEqual(bucket, trial.GpuTrialBucket('cloud-claude-gate-fixture-deployment-eu-central-1', region))
        calls = self.fake.events
        self.assertEqual(calls[calls.index('head-bucket'):calls.index('get-bucket-tagging') + 1],
                         ['head-bucket', 'head-bucket', 'create-bucket', 'head-bucket', 'get-bucket-tagging'])
        tags = ledger.rows(ledger.mapping(self.fake.bucket_setup[bucket.name]['put-bucket-tagging']), 'TagSet')
        self.assertIn({'Key': 'Name', 'Value': 'cloud-claude-gate'}, tags)

    def test_archive_plan_write_failure_aborts_the_multipart_upload(self) -> None:
        key = 'requests/gpu-size-trial/fixture/hana-tests.tar.zst'

        write_json = trial.write_json

        def fail_plan_write(path: Path, value: object) -> None:
            if path.name == 'upload.json' and 'parts' in ledger.mapping(value):
                raise OSError('Fixture lost the plan write.')
            write_json(path, value)

        with mock.patch.object(trial, 'write_json', side_effect=fail_plan_write):
            self.worker.offer_archive_multipart(self.folder, {'archive_key': key, 'expires': int(self.fake.now) + 60},
                {'bucket': 'fixture-bucket', 'bucket_region': self.fake.region}, str(trial.ARCHIVE_SINGLE_PUT_BYTES + 1))

        self.assertLess(self.fake.events.index('create-multipart-upload:' + key),
                        self.fake.events.index('abort-multipart-upload'))
        marker = ledger.mapping(cast(object, json.loads(self.fake.objects[key + '.upload.json'])))
        self.assertIn('OSError', ledger.text(marker, 'error'))

    def test_upload_uses_s3_cp_at_the_multipart_limit(self) -> None:
        payload = self.folder / 'large-payload'
        with payload.open('wb') as stream:
            _ = stream.truncate(5 * 1024**3)
        self.worker.upload(trial.GpuTrialBucket('fixture-bucket', self.fake.region), 'large-payload', payload, 5)
        self.assertEqual(self.fake.events, ['cp'])
        self.assertIn('large-payload', self.fake.objects)

    def nextest_cli(self, types: tuple[str, ...], arguments: tuple[str, ...], region: PinValue = UNPINNED,
                    daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT, *, resumable: bool = False) -> tuple[int, str, str]:
        output, errors = StringIO(), StringIO()
        with (self.hana_run_fixture(types, arguments, region=region, daily_limit=daily_limit, resumable=resumable),
              redirect_stdout(output), redirect_stderr(errors)):
            code = trial.main(['nextest', '--repo', str(self.root), '--commit', 'a' * 40,
                               '--instance-types', ','.join(types), '--', *arguments])
        return code, output.getvalue(), errors.getvalue()

    def archive_cli(self, size: str) -> tuple[int, str, str]:
        output, errors = StringIO(), StringIO()
        with (self.hana_run_fixture((size,), (), step=trial.ArchiveStep()),
              redirect_stdout(output), redirect_stderr(errors)):
            code = trial.main(['archive', '--repo', str(self.root), '--commit', 'a' * 40, '--instance-types', size])
        return code, output.getvalue(), errors.getvalue()

    def archive_run_cli(self, size: str, archive: trial.StoredHanaArchive) -> tuple[int, str, str]:
        receipt = self.root / 'archive-result.json'
        trial.write_json(receipt, {**asdict(archive), 'exit_code': 0, 'archive_upload_error': ''})
        output, errors = StringIO(), StringIO()
        arguments = ('--profile', 'ci', '-E', '(group(gpu) | group(gpu-render))')
        with (self.hana_run_fixture((size,), arguments, step=trial.ArchiveRunStep(archive)),
              redirect_stdout(output), redirect_stderr(errors)):
            code = trial.main(['archive-run', '--repo', str(self.root), '--archive-result', str(receipt),
                               '--instance-types', size])
        return code, output.getvalue(), errors.getvalue()

    @contextmanager
    def hana_run_fixture(self, types: tuple[str, ...], arguments: tuple[str, ...], *, region: PinValue = UNPINNED,
                         daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT,
                         step: trial.HanaGpuStep = trial.NEXTEST_STEP, resumable: bool = False) -> Generator[None]:
        self.fake.manifest['tree'] = 'b' * 40
        # A raw manifest, not HanaGpuRequest.fields(): the box must refuse arguments that the request refuses.
        self.fake.manifest['hana_nextest'] = {'arguments': list(arguments), 'instance_types': list(types),
            **({REGION_PIN: region.value} if isinstance(region, Pinned) else {}),
            **({trial.HANA_CARGO: step.verb} if isinstance(step, trial.CargoStep) else {}),
            **({'gpu_test_mode': step.gpu_test_mode}
               if isinstance(step, trial.NextestStep) and step.gpu_test_mode != 'all' else {}),
            **({trial.HANA_ARCHIVE: True} if isinstance(step, trial.ArchiveStep) else {}),
            **({trial.HANA_ARCHIVE_RUN: asdict(step.archive)} if isinstance(step, trial.ArchiveRunStep) else {}),
            **({OUTSIDE_DAILY_LIMIT: daily_limit.words} if isinstance(daily_limit, OutsideDailyLimit) else {})}
        self.fake.manifest['sha256'] = {name: checksum for name, checksum in
            gpu_trial_records.mapping(self.fake.manifest['sha256']).items() if name not in
            ('hana-tests.tar.zst', 'gpu_trial_wrapper.py', 'inventory.json')}
        def prepared(repo: Path, commit: str, folder: Path, request: trial.HanaGpuRequest,
                     _fallback: ExitStack | Literal['no runner'] = 'no runner') -> None:
            self.fake.manifest['trial'] = folder.name
            self.assertEqual(repo, self.root)
            self.assertEqual(commit, 'a' * 40)
            self.assertEqual(request.arguments, arguments)
            self.assertEqual(request.instance_types, types)
            self.assertEqual(request.step, step)
            for name in gpu_trial_records.mapping(self.fake.manifest['sha256']):
                _ = shutil.copyfile(self.folder / name, folder / name)
            _ = shutil.copytree(self.folder / 'cargo-home', folder / 'cargo-home')
            trial.write_json(folder / 'manifest.json', self.fake.manifest)

        def service(folder: Path, _directory: Path, _settings: Path, _execute: Callable[[Sequence[str]], int]) -> int:
            try:
                with redirect_stdout(sys.stderr):
                    self.worker.execute(folder, self.deployment)
            except (ValueError, OSError, AwsUnavailable):
                return 1
            finally:
                cleanup_pending = any(isinstance(row.trial, ledger.GateTrialBudget)
                    and row.trial.trial_id == folder.name and ledger.gate_is_open(row)
                    for row in self.book.read_snapshot().gate_reservations)
                self.assertEqual((folder / 'cargo-home').exists(), cleanup_pending or resumable)
                self.assertEqual((folder / 'closure.export').exists(), cleanup_pending or resumable)
                self.assertEqual((folder / 'inputs-removed.json').exists(), not (cleanup_pending or resumable))
            return 0

        with (mock.patch.object(trial, 'prepare_locked', side_effect=prepared),
              mock.patch.object(trial, 'start_service', side_effect=service)):
            yield

    def test_hana_nextest_uses_the_cheapest_offer_within_quota_and_settles(self) -> None:
        override_fixture_settings(conf.path('build_targets'), 'cap.hana-gpu.hana.gpu_tests=0.25')
        self.fake.nextest_sizes = {'cargo_target_bytes': 1_500_000_000}
        types = ('g4dn.2xlarge', 'g6.2xlarge', 'g6.4xlarge')
        override_fixture_settings(conf.path('cloud_gate'),
            'test_machines=' + machine_entries(types, 'gpu'))
        first, second, third = conf.read('cloud_gate').words('spot_candidate_regions')[:3]
        self.fake.quotas = {first: 4, second: 8, third: 8}
        self.fake.live_prices = {
            (first, types[0]): Decimal('.01'), (first, types[1]): Decimal('.01'),
            (second, types[0]): Decimal('.4'), (second, types[1]): Decimal('.2'), (second, types[2]): Decimal('.01'),
            (third, types[0]): Decimal('.3'), (third, types[1]): Decimal('.25'), (third, types[2]): Decimal('.01'),
        }
        booked: list[ledger.GateReservation] = []
        def before_launch(attempt: str) -> None:
            booked.extend(row for row in self.book.read_snapshot().gate_reservations if row.attempt == attempt)

        self.fake.on_launch = before_launch
        code, output, errors = self.nextest_cli(types, ('--profile', 'ci', '--test', 'shader_variants'))
        self.assertEqual(code, 0, errors)
        self.assertIn('Cargo target 1.50 GB, nextest archive —', errors)
        result = gpu_trial_records.mapping(cast(object, json.loads(output)))
        launch, = self.fake.launches
        booking, = booked
        self.assertEqual(result, {'attempt': launch['ClientToken'], 'commit': 'a' * 40, 'tree': 'b' * 40,
                                  'exit_code': 0, 'stdout': NEXTEST_PASSED, 'stderr': NEXTEST_PLAN})
        self.assertEqual(launch['InstanceType'], 'g6.2xlarge')
        self.assertEqual((booking.region, booking.usd_per_hour), (second, Decimal('.25')))
        self.assertIsInstance(booking.state, ledger.GateLaunchPending)
        settled, = self.book.read_snapshot().gate_reservations
        self.assertIsInstance(settled.state, ledger.GateTerminated)
        self.assertFalse(any(key.endswith('hana-tests.tar.zst') for key in self.fake.objects))

    def test_archive_run_books_the_get_and_reports_the_archive_cost(self) -> None:
        size = 'g6.2xlarge'
        region = self.fake.region
        other = 'us-west-2'
        self.fake.quotas = {region: 8, other: 8}
        self.fake.live_prices = {(region, size): Decimal('.3'), (other, size): Decimal('.2')}
        archive = trial.StoredHanaArchive('a' * 40, 'b' * 40, 'fixture-bucket',
            f'requests/gpu-size-trial/archive-build/{"c" * 64}/hana-tests.tar.zst',
            region, 'd' * 64, 1024**3, 7.5, 1.25)
        expected_cost = '0.00555'
        self.fake.archive_run_evidence = {
            'download_minutes': 1.5, 'test_minutes': 4.25, 'storage_cost_usd': expected_cost}
        bill_end = int(self.fake.now) // 86400 * 86400
        bill_start = bill_end - 86400
        self.fake.objects[archive.archive_s3_key] = b'fixture archive'
        midnight = datetime.fromtimestamp(bill_end, UTC)
        expiry = format_datetime(midnight + timedelta(days=5), usegmt=True)
        self.fake.expirations[archive.archive_s3_key] = f'expiry-date="{expiry}", rule-id="GateArtifacts"'
        self.fake.modified_at[archive.archive_s3_key] = (midnight - timedelta(hours=12)).isoformat()
        day = datetime.fromtimestamp(bill_start, UTC).date().isoformat()
        bill = ledger.ChargeRead(day, bill_end, bill_start, bill_end, Decimal('.50'), Decimal(0), Decimal(0), (
            ledger.UsageTypeCost('TimedStorage-ByteHrs', Decimal('.30'), Decimal(10), 'GB-Month'),
            ledger.UsageTypeCost('Requests-Tier2', Decimal('.20'), Decimal(10_000), 'Requests')))
        bills = self.state / 'charges'
        bills.mkdir(exist_ok=True)
        trial.write_json(bills / (day + '.json'), ledger.charge_record(bill))
        bookings: list[ledger.GateReservation] = []
        self.fake.on_launch = lambda attempt: bookings.extend(
            row for row in self.book.read_snapshot().gate_reservations if row.attempt == attempt)
        for stdout, expected_exit, failure in (
            (NEXTEST_PASSED, 0, ''),
            (''.join(NEXTEST_PASSED.splitlines(keepends=True)[:-1]), 1,
             'The Hana GPU result does not confirm that all selected tests passed\n'),
        ):
            with self.subTest(exit_code=expected_exit):
                self.fake.nextest_stdout = stdout
                code, output, errors = self.archive_run_cli(size, archive)
                self.assertEqual(code, expected_exit, errors)
                self.assertTrue(output, errors)
                launch, = self.fake.launches
                self.fake.launches.clear()
                booking, = bookings
                bookings.clear()
                self.assertEqual(booking.region, region)
                self.assertIsInstance(booking.state, ledger.GateLaunchPending)
                self.assertEqual(round(booking.allowance_usd, 9), Decimal('0.047607407'))
                self.assert_saved_download(aws_config.gpu_trial_root() / ledger.text(self.fake.manifest, 'trial'), booking,
                                           ('closure.export', 'payload.tar', 'source.tar', 'cargo-home.tar'),
                                           stored_bytes=archive.archive_bytes)
                self.assertFalse(any(key.endswith('hana-tests.tar.zst') for key in self.fake.put_keys))
                user_data = ledger.text(launch, 'UserData')
                command = next(line for line in user_data.splitlines() if line.endswith('> "$root/links.json"'))
                links = gpu_trial_records.mapping(cast(object, json.loads(shlex.split(command)[2])))
                url = urlsplit(ledger.text(links, 'archive_get'))
                self.assertEqual((url.hostname, url.path), (f'fixture-bucket.s3.{region}.amazonaws.com', '/' + archive.archive_s3_key))
                self.assertEqual(Decimal(ledger.text(links, 'archive_storage_cost_usd')), Decimal(expected_cost))
                result = gpu_trial_records.mapping(cast(object, json.loads(output)))
                self.assertEqual(result, {
                    'attempt': launch['ClientToken'], 'commit': archive.commit, 'tree': archive.tree, 'exit_code': expected_exit,
                    'stdout': stdout, 'stderr': NEXTEST_PLAN + failure, 'archive_bytes': 1073741824,
                    'archive_minutes': 7.5, 'archive_upload_minutes': 1.25, 'download_minutes': 1.5, 'test_minutes': 4.25,
                    'storage_cost_usd': 0.00555})

    def test_hana_launch_records_the_selected_zone_price_and_time(self) -> None:
        size = 'g6.2xlarge'
        region = self.fake.region
        zone = region + 'b'
        self.add_nextest_zone(zone)
        price = '0.247500'
        other_price = '0.30'
        latest_price = '0.260000'
        save = cloud_gate.save
        failed_write = False

        def save_launch(path: Path, fields: dict[str, object]) -> None:
            nonlocal failed_write
            if path.name == 'launch.json' and 'launched_at' in fields and (
                    case in ('report write fails', 'describe time write fails')
                    or case == 'describe time write retries' and not failed_write):
                failed_write = True
                raise OSError('The fixture could not write the launch report')
            save(path, fields)

        def update_price(_key: str) -> None:
            if case == 'latest price':
                self.fake.zone_prices[region, size][zone] = Decimal(latest_price)

        self.fake.on_put = update_price
        cases = (
            ('AWS launch time', zone, price),
            ('terminated while pending', zone, price),
            ('first describe has the launch time', zone, price),
            ('later describe has the launch time', zone, price),
            ('AWS omits the launch time', zone, price),
            ('latest price', zone, latest_price),
            ('ranking price for the launched zone', region + 'a', other_price),
            ('unreadable launch time and no price for the launched zone', region + 'c', ''),
            ('report write fails', zone, ''),
            ('describe time write fails', zone, price),
            ('describe time write retries', zone, price),
        )
        for case, launched_zone, launched_price in cases:
            with self.subTest(case=case):
                failed_write = False
                running_reads: list[int] = []

                def track_runtime(_region: str, instance_id: str) -> None:
                    if self.fake.instances[instance_id] == 'running':
                        if case == 'terminated while pending':
                            self.fake.instances[instance_id] = 'pending'
                        else:
                            running_reads.append(int(self.fake.clock()))

                self.fake.on_instance_read = track_runtime
                self.fake.zone_prices[region, size] = {region + 'a': Decimal(other_price), zone: Decimal(price)}
                self.fake.subnet_zones['subnet-' + zone] = launched_zone
                instance = f'i-fixture-{len(self.fake.launches) + 1}'
                launched_at = self.fake.clock() + 2.5
                aws_time = datetime.fromtimestamp(launched_at, UTC).isoformat()
                later_aws_time = datetime.fromtimestamp(launched_at + 1, UTC).isoformat()
                self.fake.launch_time = aws_time if case in ('AWS launch time', 'report write fails', 'terminated while pending') else None
                self.fake.described_launch_times = []
                if case in ('AWS launch time', 'first describe has the launch time'):
                    first_describe_time = later_aws_time if case == 'AWS launch time' else aws_time
                    self.fake.described_launch_times = [first_describe_time, later_aws_time]
                if case == 'later describe has the launch time':
                    self.fake.described_launch_times = [None, aws_time]
                if case == 'describe time write fails':
                    self.fake.described_launch_times = [aws_time]
                if case == 'describe time write retries':
                    self.fake.described_launch_times = [aws_time, aws_time]
                if case == 'unreadable launch time and no price for the launched zone':
                    self.fake.launch_time = 'invalid AWS timestamp'
                start = len(self.fake.events)
                with mock.patch.object(cloud_gate, 'save', new=save_launch):
                    code, output, errors = self.nextest_cli((size,), ('--test', 'shader_variants'), Pinned(region))
                self.assertEqual(code, 0, errors)
                attempt = self.fake.launch_requests[-1][3]
                trial_id = ledger.text(self.fake.manifest, 'trial')
                box = gpu_trial_records.gpu_box(aws_config.gpu_trial_root() / trial_id, trial_id, size, attempt)
                result = gpu_trial_records.mapping(cast(object, json.loads(output)))
                self.assertEqual((result['attempt'], result['exit_code']), (attempt, 0))
                expected: dict[str, object] = {'region': region, 'zone': launched_zone}
                if case != 'report write fails':
                    expected['instance'] = instance
                    expected['instance_type'] = size
                if case in ('AWS launch time', 'first describe has the launch time', 'later describe has the launch time',
                            'describe time write retries', 'terminated while pending'):
                    expected['launched_at'] = launched_at
                if launched_price:
                    expected['spot_price'] = {'usd_per_hour': launched_price, 'zone': launched_zone}
                self.assertEqual(gpu_trial_records.read_json(box / 'launch.json'), expected)
                booking, = self.book.gate_claim_reservations(attempt)
                assert isinstance(booking.state, ledger.GateTerminated)
                self.assertEqual(booking.termination_observed_at, booking.state.at)
                if case == 'terminated while pending':
                    self.assertIsNone(booking.running_started_at)
                else:
                    self.assertEqual(booking.running_started_at, running_reads[0])
                self.assertEqual(self.fake.events[start:].count('describe-spot-price-history'), 2)
                self.assertEqual(sum(index >= start for index in self.fake.discoveries), 2)

    def test_hana_nextest_uses_only_types_from_the_saved_gate_deployment(self) -> None:
        types = ('g4dn.2xlarge', 'g6.2xlarge')
        self.fake.live_prices = {(self.fake.region, types[0]): Decimal('.2'),
                                 (self.fake.region, types[1]): Decimal('.4')}
        del self.deployment['gpu_instance_types']
        code, _, errors = self.nextest_cli(types, ('--test', 'shader_variants'))
        self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT, errors)
        self.assertIn('Update the gate setup', errors)
        self.assertEqual(self.fake.events, [])
        self.deployment['gpu_instance_types'] = [types[1]]
        code, _, errors = self.nextest_cli(types, ('--test', 'shader_variants'))
        self.assertEqual(code, 0, errors)
        launch, = self.fake.launches
        self.assertEqual(launch['InstanceType'], types[1])
        for requested, reason in (
            (('c7a.4xlarge',), 'Hana nextest requires GPU instance types'),
            (('c7a.4xlarge', types[1]), 'A Hana request cannot mix standard and GPU Spot types'),
        ):
            with self.subTest(requested=requested):
                arguments = ('--test', 'shader_variants')
                start = len(self.fake.events)
                code, output, errors = self.nextest_cli(requested, arguments)
                self.assertEqual((code, output), (trial.NEXTEST_INFRASTRUCTURE_EXIT, ''))
                self.assertEqual(errors.splitlines(), ['Hana GPU infrastructure failure: ' + reason])
                self.assertEqual(self.fake.events[start:], [])
                with self.assertRaisesRegex(ValueError, reason):
                    _ = trial.nextest_request({'hana_nextest': {
                        'arguments': list(arguments), 'instance_types': list(requested)}})
        output, errors = StringIO(), StringIO()
        start = len(self.fake.events)
        with redirect_stdout(output), redirect_stderr(errors):
            code = trial.main(['archive', '--repo', str(self.root), '--commit', 'a' * 40, '--instance-types', types[1]])
        self.assertEqual((code, output.getvalue()), (1, ''))
        self.assertEqual(errors.getvalue().splitlines(), ['GPU size trial refused: Hana archive requires standard Spot instance types'])
        self.assertEqual(self.fake.events[start:], [])

    def test_archive_reports_the_result_after_the_worker_offers_multipart_links(self) -> None:
        cpu = 'c7a.4xlarge'
        self.fake.live_prices[self.fake.region, cpu] = Decimal('.15')
        self.fake.quotas[self.fake.region] = 16
        self.fake.lose_nextest_result = True
        self.deployment['instance_types'] = [cpu]
        override_fixture_settings(conf.path('cloud_gate'),
            'hana_cpu_spot_max_usd_per_hour={"c7a.4xlarge":".25"}\n'
            + '# range: 0..\ngpu_size_trial.transfer_usd_per_gb=0.02')
        trial.write_json(self.root / 'targets/aws/gate-deployment.json', self.deployment)
        bill_end = int(self.fake.now) // 86400 * 86400
        bill_start = bill_end - 86400
        day = datetime.fromtimestamp(bill_start, UTC).date().isoformat()
        bill = ledger.ChargeRead(day, bill_end, bill_start, bill_end, Decimal('.30'), Decimal(0), Decimal(0),
            (ledger.UsageTypeCost('TimedStorage-ByteHrs', Decimal('.30'), Decimal(10), 'GB-Month'),))
        bills = self.state / 'charges'
        bills.mkdir(exist_ok=True)
        trial.write_json(bills / (day + '.json'), ledger.charge_record(bill))
        size = 5_000_000_001
        minutes = 7.5
        archive_key = ''
        attempt = ''
        case = ''
        before_upload: list[ledger.GateReservation] = []
        archive_writes: list[str] = []
        upload = self.root / 'multipart-guest'
        upload.mkdir()
        curl = upload / 'curl'
        _ = curl.write_text('#!' + sys.executable + '\n' + r"""
import hashlib, os, shutil, sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree

folder = Path(os.environ['FIXTURE_MULTIPART_ROOT'])
args = sys.argv[1:]
destination = args[-1]
if destination == 'fixture-plan':
    print((folder / 'plan.json').read_text())
else:
    if destination in ('fixture-report', 'fixture-progress'):
        shutil.copyfile(args[args.index('-T') + 1], folder / destination)
        operation = destination
    elif '-T' in args:
        number, = parse_qs(urlsplit(destination).query)['partNumber']
        data = Path(args[args.index('-T') + 1]).read_bytes()
        (folder / ('part-' + number)).write_bytes(data)
        print('ETag: ' + hashlib.sha256(data).hexdigest())
        operation = 'part-' + number
    else:
        assert args[args.index('-X') + 1] == 'POST'
        document = ElementTree.fromstring(sys.stdin.read())
        assert document.tag == 'CompleteMultipartUpload'
        with (folder / 'stored-archive').open('wb') as archive:
            for part in document.findall('Part'):
                data = (folder / ('part-' + part.findtext('PartNumber'))).read_bytes()
                assert hashlib.sha256(data).hexdigest() == part.findtext('ETag')
                archive.write(data)
        print('<CompleteMultipartUploadResult />')
        operation = 'complete'
    with (folder / 'writes').open('a') as record:
        print(operation, file=record)
print('\n200', end='')
""")
        curl.chmod(0o700)

        def launched(value: str) -> None:
            nonlocal archive_key, attempt
            attempt = value
            before_upload.extend(row for row in self.book.read_snapshot().gate_reservations if row.attempt == attempt)
            archive_key = f"requests/gpu-size-trial/{self.fake.manifest['trial']}/{attempt}/hana-tests.tar.zst"
            self.fake.objects[f'artifacts/gpu-size-trial/{attempt}/progress.json'] = json.dumps({
                'step': 'archive multipart', 'at': int(self.fake.now), 'line': str(size)}).encode()
            self.fake.objects[f'artifacts/gpu-size-trial/{attempt}/archive-build.json'] = self.fake.archive_result(
                attempt, size, minutes, 'The archive upload did not finish')

        def refuse_plan(path: Path) -> None:
            if path.name == 'upload.json' and 'parts' in gpu_trial_records.read_json(path):
                raise AwsUnavailable('The fixture refuses the archive plan')

        def guest_reads_plan(key: str) -> None:
            if key != archive_key + '.upload.json':
                return
            plan = gpu_trial_records.mapping(cast(object, json.loads(self.fake.objects[key])))
            if case == 'plan upload refused':
                self.assertEqual(plan, {'error': 'Prepare the archive multipart upload: AwsUnavailable'})
                self.fake.objects[f'artifacts/gpu-size-trial/{attempt}/finished.json'] = self.fake.archive_result(
                    attempt, size, minutes, ledger.text(plan, 'error'))
                return
            parts = gpu_trial_records.string_list(plan['parts'])
            first = urlsplit(parts[0])
            self.assertEqual(first.netloc, f'{self.deployment["bucket"]}.s3.{self.fake.region}.amazonaws.com')
            self.assertEqual(first.path, '/' + archive_key)
            self.assertEqual(parse_qs(first.query)['uploadId'], ['fixture+/='])
            self.assertEqual([parse_qs(urlsplit(url).query)['partNumber'] for url in parts],
                             [[str(number)] for number in range(1, 39)])
            if case in ('Spot reclaimed', 'regional Spot reclaimed'):
                instance = f'i-fixture-{len(self.fake.launches)}'
                self.fake.instances[instance] = 'terminated'
                self.fake.state_reason = {'Code': 'Server.SpotInstanceTermination', 'Message': 'Fixture reclaimed the box'}
            else:
                # Exercise the 38 signed URLs with one byte in each part.
                content = bytes(range(38))
                payload = upload / 'archive.tar.zst'
                _ = payload.write_bytes(content)
                measurements = upload / 'measurements.json'
                _ = measurements.write_bytes(self.fake.objects[f'artifacts/gpu-size-trial/{attempt}/archive-build.json'])
                trial.write_json(upload / 'plan.json', plan)
                deadline = self.fake.clock() + TEST_HANG_GUARD_SECS
                environment = {'PATH': str(upload) + os.pathsep + os.environ.get('PATH', ''),
                               'FIXTURE_MULTIPART_ROOT': str(upload)}
                with (mock.patch.dict(os.environ, environment), mock.patch.object(trial, 'ARCHIVE_PART_BYTES', 1),
                      mock.patch.object(trial, 'time', mock.Mock(monotonic=self.fake.clock, time=self.fake.clock))):
                    _ = trial.archive_transfer('Publish archive measurements', deadline,
                                               '-T', str(measurements), 'fixture-report')
                    checksum = trial.upload_hana_archive_parts(payload, len(content), {
                        'progress': 'fixture-progress', 'archive_plan': 'fixture-plan',
                        'archive_plan_wait_seconds': str(TEST_HANG_GUARD_SECS)}, deadline)
                self.assertEqual((upload / 'stored-archive').read_bytes(), content)
                self.assertEqual(checksum, trial.digest(upload / 'stored-archive'))
                archive_writes.extend((upload / 'writes').read_text().splitlines())
                self.fake.objects[f'artifacts/gpu-size-trial/{attempt}/finished.json'] = self.fake.archive_result(
                    attempt, size, minutes, '')

        self.fake.on_launch = launched
        self.fake.on_put = guest_reads_plan
        home = self.fake.region
        remote = 'us-west-2'
        for case, launch_region, expected_status, upload_error in (
            ('uploaded', home, 0, ''),
            ('Spot reclaimed', home, 1, 'Spot reclaimed: Fixture reclaimed the box'),
            ('plan upload refused', home, 1, 'Prepare the archive multipart upload: AwsUnavailable'),
            ('regional Spot reclaimed', remote, 1, 'Spot reclaimed: Fixture reclaimed the box'),
            ('regional upload', remote, 0, ''),
        ):
            with self.subTest(case=case):
                self.fake.quotas = {launch_region: 16}
                self.fake.live_prices[launch_region, cpu] = Decimal('.15')
                self.fake.allow_regional_buckets = launch_region != home
                self.fake.on_put_path = refuse_plan if case == 'plan upload refused' else None
                event_start = len(self.fake.events)
                code, output, errors = self.archive_cli(cpu)
                self.assertEqual(code, expected_status, errors)
                line, = output.splitlines()
                result = gpu_trial_records.mapping(cast(object, json.loads(line)))
                self.assertEqual(
                    (result['archive_gb'], result['archive_minutes'], result['archive_s3_key'], result['archive_region']),
                    (5.000000001, minutes, archive_key, home))
                self.assertEqual(result['archive_upload_error'], upload_error)
                self.assertEqual(self.fake.events.count('create-multipart-upload:' + archive_key), 1)
                self.assertEqual(self.fake.events[event_start:].count('abort-multipart-upload'),
                                 int(case == 'plan upload refused'))
                booking = next(row for row in self.book.read_snapshot().gate_reservations if row.attempt == attempt)
                self.assertFalse(ledger.gate_is_open(booking))
                if case in ('Spot reclaimed', 'regional Spot reclaimed'):
                    self.assertEqual(self.fake.events[event_start:].count('get-object:archive-build.json'), 1)
                    self.assertEqual(booking.allowance_usd, before_upload[-1].allowance_usd)
                if launch_region == remote:
                    self.assertEqual(booking.region, remote)
                    launch = self.fake.launches[-1]
                    command = next(line for line in ledger.text(launch, 'UserData').splitlines()
                                   if line.endswith('> "$root/links.json"'))
                    links = gpu_trial_records.mapping(cast(object, json.loads(shlex.split(command)[2])))
                    for name in ('archive_put', 'archive_head', 'archive_plan', 'archive_build', 'finished'):
                        self.assertEqual(urlsplit(ledger.text(links, name)).hostname,
                                         f'fixture-bucket.s3.{home}.amazonaws.com')
                    bucket = 'cloud-claude-gate-fixture-deployment-' + remote
                    download = next(line for line in ledger.text(launch, 'UserData').splitlines()
                                    if line.startswith('download payload.tar '))
                    self.assertEqual(urlsplit(shlex.split(download)[-1]).hostname,
                                     f'{bucket}.s3.{remote}.amazonaws.com')
                    self.assertIn((home, 'fixture-bucket', archive_key + '.upload.json'), self.fake.put_locations)
                if case == 'regional upload':
                    self.assertAlmostEqual(ledger.gate_allowance(booking).usd, Decimal('.180374'), places=5)
                elif case == 'uploaded':
                    # The verified 5 GB object costs less than the 100 GiB reserve.
                    self.assertAlmostEqual(ledger.gate_allowance(booking).usd, Decimal('.080374'), places=5)
                    # The fixture costs USD .080163697525 before the archive writes.
                    write_cost = ledger.gate_allowance(booking).usd - Decimal('.080163697525')
                    self.assertAlmostEqual(write_cost / Decimal('.000005'), Decimal(43), places=5)
                    create_calls = self.fake.events.count('create-multipart-upload:' + archive_key)
                    plan_writes = self.fake.put_keys.count(archive_key + '.upload.json')
                    observed_writes = len(archive_writes) + create_calls + plan_writes
                    self.assertAlmostEqual(write_cost / Decimal('.000005'), Decimal(observed_writes), places=5)

    def test_worker_refuses_standard_nextest_without_the_gpu_exclusion(self) -> None:
        groups = 'group(=fixture-gpu) | group(/^fixture-gpu-/)'
        override_fixture_settings(conf.path('build_targets'), f'gpu_test_filter={groups}')
        exclusion = f'not ({groups})'
        for index, filters in enumerate((
            (), ('-E', f'not ({GPU_GROUP_FILTER})'), ('-E', f'all() | package(hana) & {exclusion}'),
            ('-E', exclusion, '--filterset=all()'), ('-E', exclusion, '-vEall()'), ('--', '-E', exclusion),
        )):
            with self.subTest(filters=filters):
                folder = self.folder.with_name(f'unsafe-standard-{index}')
                _ = shutil.copytree(self.folder, folder)
                trial.write_json(folder / 'manifest.json', {**self.fake.manifest, 'trial': folder.name, 'tree': 'b' * 40,
                    'hana_nextest': {'arguments': ['--workspace', *filters], 'instance_types': ['c7a.4xlarge'],
                                     'gpu_test_mode': 'none'}})
                reason = 'Hana nextest on standard Spot requires one filter that excludes the configured GPU groups'
                with self.assertRaisesRegex(ValueError, reason):
                    self.worker.execute(folder, self.deployment)
                self.assertEqual(self.fake.events, [])
                self.assertEqual(gpu_trial_records.read_json(folder / 'run-error.json')['reason'], reason)

    def test_hana_cpu_offers_use_the_cheapest_cpu_within_the_lane_cap(self) -> None:
        cpus = ('c7a.4xlarge', 'm7a.4xlarge')
        override_fixture_settings(conf.path('cloud_gate'), 'machines=' + machine_entries(cpus))
        first, second = cpus
        override_fixture_settings(conf.path('cloud_gate'),
            'hana_cpu_spot_max_usd_per_hour=' + json.dumps({first: '.30', second: '.22'}))
        request = trial.HanaGpuRequest(('--workspace',), cpus, region=Pinned(self.fake.region),
                                       step=trial.CargoStep('check'))
        limits = trial.hana_nextest_limits(request)
        self.assertEqual(limits.spot_max_usd_per_hour, {first: Decimal('.25'), second: Decimal('.22')})
        self.fake.live_prices = {(self.fake.region, first): Decimal('.25'), (self.fake.region, second): Decimal('.20')}
        ranked = self.worker.select_nextest_offer(self.deployment, limits.spot_max_usd_per_hour,
            lifetime_minutes=limits.lifetime_minutes, request=request, check_quota=False)
        assert isinstance(ranked, tuple), ranked
        self.assertEqual([row.instance_type for row in ranked], [second, first])
        self.fake.live_prices = {(self.fake.region, size): Decimal('.26') for size in cpus}
        self.assertIsInstance(self.worker.select_nextest_offer(self.deployment, limits.spot_max_usd_per_hour,
            lifetime_minutes=limits.lifetime_minutes, request=request, check_quota=False), trial.NoEligibleHanaGpuOffer)

    def test_hana_cargo_uses_the_standard_price_cap_and_saved_gate_deployment(self) -> None:
        cpu = 'c7a.4xlarge'
        override_fixture_settings(conf.path('cloud_gate'), 'machines=' + machine_entries((cpu, 'm7a.4xlarge')))
        self.fake.live_prices[self.fake.region, cpu] = Decimal('.15')
        self.fake.quotas[self.fake.region] = 16
        check = trial.CargoStep('check')
        for caps, grants, reason, step in (
            ({'m7a.4xlarge': '.25'}, [cpu, 'm7a.4xlarge'], 'No Hana standard Spot price cap for ' + cpu, check),
            ({cpu: '.25'}, [], 'Update the gate setup', check),
            ({cpu: '.25'}, [cpu], '', check),
            ({cpu: '.25'}, [cpu], '', trial.NextestStep('none')),
        ):
            with self.subTest(caps=caps, grants=grants, step=step):
                arguments: tuple[str, ...] = ('--workspace',)
                if isinstance(step, trial.NextestStep):
                    arguments += ('-E', f'package(hana) & (test(draws) | test(renders)) & not ({GPU_GROUP_FILTER})')
                request = trial.HanaGpuRequest(arguments, (cpu,), step=step)
                override_fixture_settings(conf.path('cloud_gate'), 'hana_cpu_spot_max_usd_per_hour=' + json.dumps(caps))
                trial.write_json(self.root / 'targets/aws/gate-deployment.json',
                                 {**self.deployment, 'instance_types': [cpu, 'm7a.4xlarge']})
                self.deployment['instance_types'] = grants
                start = len(self.fake.events)
                quota_start = len(self.fake.quota_reads)
                with self.hana_run_fixture(request.instance_types, request.arguments, step=request.step):
                    if reason:
                        with self.assertRaisesRegex(ValueError, reason):
                            _ = trial.run_nextest(self.root, 'a' * 40, request)
                        self.assertEqual(self.fake.events[start:], [])
                    else:
                        result = trial.run_nextest(self.root, 'a' * 40, request)
                        self.assertEqual(result.exit_code, 0)
                        launch = self.fake.launches[-1]
                        self.assertEqual(launch['InstanceType'], cpu)
                        market = gpu_trial_records.mapping(launch['InstanceMarketOptions'])
                        self.assertEqual(gpu_trial_records.mapping(market['SpotOptions'])['MaxPrice'], '0.25')
                        if isinstance(step, trial.NextestStep):
                            self.assertEqual({code for _, code in self.fake.quota_reads[quota_start:]}, {'L-34B43A08'})
                            key = f'requests/gpu-size-trial/{self.fake.manifest["trial"]}/payload.tar'
                            with tarfile.open(fileobj=BytesIO(self.fake.objects[key])) as archive:
                                guest = archive.extractfile('guest.py')
                                assert guest is not None
                                self.assertIn(b'REQUIRE_HARDWARE_VULKAN = False', guest.read())

    def test_nextest_refuses_empty_selection_and_incomplete_pass_evidence(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        for arguments in (('--help',), ('--profile', 'ci'), ('--retries', '2'), ('--profile=ci', '--', '--skip', 'draws'),
                          ('--test', 'shader_variants', '--no-tests=pass')):
            with self.subTest(arguments=arguments):
                code, output, errors = self.nextest_cli((size,), arguments)
                self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT, errors)
                self.assertEqual(output, '')
        for config_option in (('--config-file', 'caller.toml'), ('--config-file=caller.toml',)):
            with self.subTest(config_option=config_option):
                code, output, errors = self.nextest_cli((size,), ('--test', 'shader_variants', *config_option))
                self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT, errors)
                self.assertEqual(output, '')
                self.assertIn('Hana refuses repair flags and command path overrides', errors)
        self.assertEqual(self.fake.events, [])
        for stdout, stderr, names in (('', '', ()),
                (NEXTEST_PASSED, '    Starting 2 tests across 1 binary\n', ()),
                (NEXTEST_PASSED, NEXTEST_PLAN, ('--', 'draws', 'missing', '--exact'))):
            with self.subTest(stdout=stdout, stderr=stderr, names=names):
                self.fake.nextest_stdout, self.fake.nextest_stderr = stdout, stderr
                code, output, errors = self.nextest_cli((size,), ('--test', 'shader_variants', *names))
                self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT, errors)
                self.assertEqual(output, '')
                self.assertIn('has no passing test for the filter missing' if names
                              else 'does not confirm that all selected tests passed', errors)

    def test_launch_timeout_does_not_publish_arguments_or_signed_links(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        self.fake.launch_timeout = True
        with mock.patch.dict(os.environ, BUILDLOG_UNIT='tools'):
            code, output, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
        self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT)
        self.assertEqual(output, '')
        *transfers, failure = errors.strip().splitlines()
        self.assertEqual(failure, 'Hana GPU infrastructure failure: run-instances: TimeoutExpired')
        self.assertEqual(len(transfers), 6)
        for name, started, done in zip(('closure', 'source', 'cargo-home'), transfers[::2], transfers[1::2], strict=True):
            prefix = rf'^2026-01-15 12:00:00 UTC GPU trial {name} [0-9a-f]{{12}} upload to us-east-1'
            self.assertRegex(started, prefix + r' started, 0\.00 GB$')
            self.assertRegex(done, prefix + r' done in \d+\.\d{2} s$')
        folder = aws_config.gpu_trial_root() / str(self.fake.manifest['trial'])
        self.assertEqual(gpu_trial_records.read_json(folder / 'run-error.json')['reason'], 'run-instances: TimeoutExpired')
        launch = gpu_trial_records.read_json(folder / 'boxes' / size / 'launch.json')
        self.assertEqual(set(launch), {'region', 'zone'})
        self.assertNotIn('subnet-fixture', (folder / 'online.json').read_text())
        booking, = self.book.read_snapshot().gate_reservations
        self.assertIsInstance(booking.state, ledger.GateLaunchPending)
        row, = self.book.launches()
        self.assertEqual((row['attempt'], row['mode'], row['result']), (booking.attempt, 'gpu-size-trial', 'fallback'))
        self.assertEqual(gpu_trial_records.mapping(row['gate_job'])['unit'], 'tools')
        self.assertNotIn('error_code', row)
        self.assertNotIn('reason', row)

    def test_nextest_allows_open_cpu_gate_and_refuses_open_gpu_trial(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        now = int(self.fake.now)
        cpu_gate = ledger.GateReservation('earlier-attempt', now, now + 600, Decimal('.2'), Decimal(0),
                                          region=self.fake.region, instance_type='c7a.4xlarge')
        gpu_trial = replace(cpu_gate, instance_type=size, mode='gpu-size-trial',
                            trial=ledger.GateTrialBudget('earlier-trial', Decimal('6')))
        cases = (
            ('open CPU gate', cpu_gate, 0, (size,)),
            ('open GPU trial', gpu_trial, trial.NEXTEST_INFRASTRUCTURE_EXIT, ()),
        )
        for name, reservation, expected_code, expected_launches in cases:
            with self.subTest(booking=name):
                book = ledger.CostLedger(self.state / reservation.instance_type)
                book.record_inventory(ledger.ResourceInventory(reservation.at - 1, (), 'fixture', builder_removed=True))
                self.assertIsInstance(book.reserve_gate(self.settings, reservation), ledger.GateReserved)
                launch_start = len(self.fake.launches)
                started = self.fake.now
                with (mock.patch.object(self, 'book', book), mock.patch.object(self.worker.gates, 'book', book)):
                    code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
                self.assertEqual(code, expected_code, errors)
                launches = tuple(row['InstanceType'] for row in self.fake.launches[launch_start:])
                self.assertEqual(launches, expected_launches)
                if expected_code == trial.NEXTEST_INFRASTRUCTURE_EXIT:
                    self.assertIn('An earlier GPU trial booking remains open.', errors)
                    self.assertEqual(self.fake.now - started,
                                     cloud_gate.settings().whole('hana_gpu_lifetime_minutes') * 60)
                    self.assertEqual(errors.splitlines().count('waits for the confirmed end of the last GPU machine'), 1)
                earlier = next(row for row in book.read_snapshot().gate_reservations if row.attempt == reservation.attempt)
                self.assertTrue(ledger.gate_is_open(earlier))

    def test_nextest_retry_checks_bookings_from_previous_trial_ids(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        self.fake.unconfirmed = True
        self.fake.lose_nextest_result = True
        first, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
        self.assertEqual(first, trial.NEXTEST_INFRASTRUCTURE_EXIT)
        self.assertIn('termination remains unconfirmed', errors)
        calls = self.fake.events.copy()
        first_trial = self.fake.manifest['trial']
        retry, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
        self.assertEqual(retry, trial.NEXTEST_INFRASTRUCTURE_EXIT)
        self.assertNotEqual(self.fake.manifest['trial'], first_trial)
        self.assertIn('Complete cleanup for that run, then retry.', errors)
        self.assertEqual(self.fake.events, calls)

    def test_nextest_launch_waits_until_the_earlier_booking_closes(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        now = int(self.fake.clock())
        earlier = ledger.GateReservation('earlier-attempt', now, now + 600, Decimal('.2'), Decimal(0),
            region=self.fake.region, instance_type=size, mode='gpu-size-trial',
            trial=ledger.GateTrialBudget('earlier-trial', Decimal('6')))
        self.assertIsInstance(self.book.reserve_gate(self.settings, earlier), ledger.GateReserved)
        instance = 'i-earlier'
        self.book.resolve_gate(earlier.attempt, ledger.GateRunning(instance))
        self.fake.instances[instance] = 'shutting-down'
        pauses: list[float] = []

        def pause(seconds: float) -> None:
            pauses.append(seconds)
            self.fake.pause(seconds)
            if len(pauses) == 2:
                self.assertEqual(self.fake.launches, [])
                self.fake.instances[instance] = 'terminated'
                self.book.resolve_gate(earlier.attempt, ledger.GateTerminated(int(self.fake.clock()), instance))

        with mock.patch.object(self.worker.gates, 'pause', new=pause):
            code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
        self.assertEqual(code, 0, errors)
        self.assertEqual(pauses, [cloud_gate.settings().whole('gpu_size_trial_result_poll_s')] * 2)
        self.assertEqual(errors.splitlines().count('waits for the confirmed end of the last GPU machine'), 1)
        self.assertEqual(len(self.fake.launches), 1)

    def test_nextest_reconciles_the_earlier_booking_before_pausing(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        now = int(self.fake.clock())
        earlier = ledger.GateReservation('earlier-attempt', now, now + 600, Decimal('.2'), Decimal(0),
            region=self.fake.region, instance_type=size, mode='gpu-size-trial',
            trial=ledger.GateTrialBudget('earlier-trial', Decimal('6')))
        self.assertIsInstance(self.book.reserve_gate(self.settings, earlier), ledger.GateReserved)
        instance = 'fixture-earlier-box'
        self.book.resolve_gate(earlier.attempt, ledger.GateRunning(instance))
        self.fake.instances[instance] = 'terminated'

        def reconcile() -> None:
            self.book.resolve_gate(earlier.attempt, ledger.GateTerminated(int(self.fake.clock()), instance))

        def pause(seconds: float) -> None:
            saved, = self.book.read_snapshot().gate_reservations
            self.assertIsInstance(saved.state, ledger.GateTerminated)
            self.assertEqual(self.fake.launches, [])
            self.fake.pause(seconds)

        with (mock.patch.object(self.worker.gates, 'start_reconcile', side_effect=reconcile) as start,
              mock.patch.object(self.worker.gates, 'pause', side_effect=pause) as paused):
            code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))

        self.assertEqual(code, 0, errors)
        start.assert_called_once_with()
        paused.assert_called_once_with(cloud_gate.settings().whole('gpu_size_trial_result_poll_s'))
        self.assertEqual([row['InstanceType'] for row in self.fake.launches], [size])

    def test_nextest_saves_complete_result_when_cleanup_is_unconfirmed(self) -> None:
        size = 'g6.2xlarge'
        claim = self.prepare_assigned_trial()
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        self.fake.unconfirmed = True
        with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()):
            self.worker.execute(self.folder, self.deployment)
        self.assertEqual(output.getvalue().splitlines().count('end of the machine requested, not yet confirmed'), 1)
        receipt = gpu_trial_records.read_json(self.folder / 'online-result.json')
        booking, = self.book.read_snapshot().gate_reservations
        self.assertEqual(receipt, {'trial': claim, 'status': 'complete', 'attempt': booking.attempt, 'instance_type': size})
        box = gpu_trial_records.gpu_box(self.folder, claim, size, booking.attempt)
        self.assertEqual(gpu_trial_records.read_json(box / 'finished.json')['status'], 'complete')
        self.assertIsInstance(booking.cleanup, ledger.GateCleanupPending)
        self.assertTrue(ledger.gate_is_open(booking))

    def run_assigned_nextest_with_pending_cleanup(self, claim: str, *, stale_complete_receipt: bool = False,
                                                 regional: bool = False
                                                 ) -> trial.HanaGpuNextestResult:
        _ = self.prepare_assigned_trial()
        size = 'g6.2xlarge'
        request = trial.HanaGpuRequest(('--test', 'shader_variants'), (size,))
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        self.fake.unconfirmed = True
        pid = os.getpid()
        owner = process_start.process_start(pid)
        assert isinstance(owner, process_start.Started), owner
        paths = claim_state.state_paths('hana-gpu')
        paths.directory.mkdir(parents=True, exist_ok=True)
        trial.write_json(paths.run, {'claim_id': claim, 'episode': 'fixture-episode', 'attempt': 'fixture-attempt',
            'pid': pid, 'proc_start': owner.start, 'submitting_session': '', 'what': 'Hana GPU nextest',
            'worktree': str(self.root), 'since': datetime.now(UTC).isoformat(), 'remote_host': 'hana-gpu',
            **({'gpu_region': ''} if regional else {})})
        book = ledger.CostLedger(target_config.ssh_target_state_directory('aws'))
        book.record_inventory(ledger.ResourceInventory(int(self.fake.now) - 1, (), 'fixture', builder_removed=True))

        def prepare(_repo: Path, _commit: str, folder: Path, _request: trial.HanaGpuRequest, _fallback: ExitStack) -> None:
            self.fake.manifest['trial'] = claim
            for name in gpu_trial_records.mapping(self.fake.manifest['sha256']):
                _ = shutil.copyfile(self.folder / name, folder / name)
            (folder / 'cargo-home').mkdir()
            trial.write_json(folder / 'manifest.json', self.fake.manifest)

        def service(folder: Path, directory: Path, settings: Path, _execute: Callable[[Sequence[str]], int], *,
                    assigned: bool) -> int:
            self.assertTrue(assigned)
            arguments = ['--directory', str(directory), '--settings', str(settings), '--assigned']
            with redirect_stdout(sys.stderr):
                status = trial.online_main(['--worker', str(folder), *arguments])
                if stale_complete_receipt:
                    self.assertEqual(status, 1)
                    receipt = folder / 'online-result.json'
                    self.assertFalse(receipt.exists())
                    self.assertEqual(gpu_trial_records.read_json(folder / 'run-error.json')['reason'],
                                     'GPU box termination remains unconfirmed; the next box cannot launch')
                    booking, = book.read_snapshot().gate_reservations
                    trial.write_json(receipt, {'status': 'complete', 'attempt': booking.attempt, 'instance_type': size})
                return trial.online_main(['--cleanup', str(folder), *arguments])

        with (mock.patch.object(trial, 'prepare_locked', new=prepare), mock.patch.object(trial, 'start_service', new=service),
              mock.patch.object(trial, 'gate_deployment', return_value=self.deployment),
              mock.patch.object(self.worker.gates, 'book', book),
              mock.patch.object(cloud_gate, 'GateWorker', return_value=self.worker.gates)):
            return trial.run_nextest(self.root, 'a' * 40, request, launch=trial.AssignedHanaGpuLaunch(claim, lambda: None))

    def test_assigned_nextest_returns_the_complete_result_with_cleanup_pending(self) -> None:
        claim = 'a' * 32
        with redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors:
            result = self.run_assigned_nextest_with_pending_cleanup(claim)
        self.assertEqual((result.exit_code, result.stdout, result.stderr), (0, NEXTEST_PASSED, NEXTEST_PLAN))
        self.assertEqual(output.getvalue(), '')
        self.assertEqual(errors.getvalue().splitlines().count('end of the machine requested, not yet confirmed'), 1)
        self.assertTrue(trial.assigned_gpu_cleanup_pending(claim))
        self.assertFalse(gpu_trial_records.assigned_gpu_cleanup_confirmed(claim))
        book = ledger.CostLedger(target_config.ssh_target_state_directory('aws'))
        booking, = book.read_snapshot().gate_reservations
        self.assertIsInstance(booking.cleanup, ledger.GateCleanupPending)
        self.assertTrue(ledger.gate_is_open(booking))
        self.assertTrue(cloud_gate.cleanup_due(booking, int(self.fake.now)))

    def test_assigned_nextest_reports_the_spot_reason_while_cleanup_is_pending(self) -> None:
        claim = 'a' * 32
        self.fake.lose_nextest_result = True
        self.fake.state_reason = {'Code': 'Server.SpotInstanceTermination', 'Message': 'Spot capacity was reclaimed'}

        def shut_down(_region: str, instance: str) -> None:
            self.fake.instances[instance] = 'shutting-down'

        self.fake.on_instance_read = shut_down
        with (redirect_stderr(StringIO()), self.assertRaisesRegex(ValueError, '^Spot reclaimed: Spot capacity was reclaimed')):
            _ = self.run_assigned_nextest_with_pending_cleanup(claim)

        self.assertTrue(trial.assigned_gpu_cleanup_pending(claim))
        self.assertFalse(gpu_trial_records.assigned_gpu_cleanup_confirmed(claim))

    def test_unreadable_launch_record_keeps_the_regional_claim_until_reconciliation(self) -> None:
        claim = 'a' * 32
        override_fixture_settings(conf.path('cloud_gate'), '# whole: 1..\nhana_gpu_runs_per_region=1')
        self.fake.lose_nextest_result = True

        def damage_launch(_region: str, instance: str) -> None:
            self.fake.instances[instance] = 'shutting-down'
            attempt = ledger.text(self.fake.launches[-1], 'ClientToken')
            box = gpu_trial_records.gpu_box(aws_config.gpu_trial_root() / claim, claim, 'g6.2xlarge', attempt)
            _ = (box / 'launch.json').write_text('{')
            self.fake.on_instance_read = lambda _region, _instance: None

        self.fake.on_instance_read = damage_launch
        start_reconcile = cloud_gate.GateWorker.start_reconcile
        with (mock.patch.object(self.worker.gates, 'start_reconcile',
                  side_effect=lambda: start_reconcile(self.worker.gates)),
              mock.patch.object(cloud_gate, 'start_reconcile_service') as reconcile,
              redirect_stderr(StringIO()), self.assertRaisesRegex(ValueError, 'termination remains unconfirmed')):
            _ = self.run_assigned_nextest_with_pending_cleanup(claim, regional=True)

        book = ledger.CostLedger(target_config.ssh_target_state_directory('aws'))
        booking, = book.read_snapshot().gate_reservations
        self.assertIsInstance(booking.cleanup, ledger.GateCleanupPending)
        reconcile.assert_called_once()
        self.assertTrue(trial.assigned_gpu_cleanup_pending(claim))
        self.assertFalse(gpu_trial_records.assigned_gpu_cleanup_confirmed(claim))

        paths = claim_state.state_paths('hana-gpu')
        with mock.patch.object(gpu_trial_records, 'gpu_claim_owner_ended', return_value=True), claim_state.locked(paths.lock):
            retained, = gpu_trial_records.live_gpu_claims(paths)
            self.assertEqual(retained.record.get('gpu_region'), self.fake.region)

        self.fake.instances['i-fixture-1'] = 'terminated'
        with mock.patch.object(self.worker.gates, 'book', book):
            self.worker.gates.reconcile()

        self.assertTrue(gpu_trial_records.assigned_gpu_cleanup_confirmed(claim))
        settled, = book.read_snapshot().gate_reservations
        self.assertFalse(ledger.gate_is_open(settled))
        with mock.patch.object(gpu_trial_records, 'gpu_claim_owner_ended', return_value=True), claim_state.locked(paths.lock):
            self.assertEqual(gpu_trial_records.live_gpu_claims(paths), ())

    def test_cleanup_uses_the_attempt_tag_when_the_launch_record_is_unreadable(self) -> None:
        trial_id = ledger.text(self.fake.manifest, 'trial')
        size = self.fake.types[0]
        attempt = gpu_trial_records.gpu_attempt_id(trial_id, size)
        now = int(self.fake.now)
        booking = ledger.GateReservation(attempt, now, now + 600, Decimal('.2'), Decimal(0),
            instance_type=size, region=self.fake.region, mode='gpu-size-trial',
            trial=ledger.GateTrialBudget(trial_id, Decimal('6')))
        self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)
        box = gpu_trial_records.gpu_box(self.folder, trial_id, size, attempt)
        box.mkdir(parents=True)
        _ = (box / 'launch.json').write_text('{')
        trial.write_json(box / 'request.json', {'attempt': attempt})
        self.fake.unconfirmed = True
        self.fake.instances['i-uncertain'] = 'running'
        call = self.worker.gates.cleanup_call
        discovered = False

        def find_instance(region: str, operation: Literal['terminate-instances', 'describe-instances'],
                          *arguments: str, deadline: float) -> dict[str, object] | Literal['deadline reached']:
            if arguments[:1] == ('--filters',):
                self.assertEqual((region, operation, arguments),
                                 (self.fake.region, 'describe-instances', ('--filters', 'Name=tag:GateAttempt,Values=' + attempt)))
                return {'Reservations': [{'Instances': [{'InstanceId': 'i-uncertain'}]}] if discovered else []}
            return call(region, operation, *arguments, deadline=deadline)

        with (mock.patch.object(self.worker.gates, 'cleanup_call', new=find_instance),
              mock.patch.object(self.worker.gates, 'start_reconcile',
                  side_effect=lambda: cloud_gate.GateWorker.start_reconcile(self.worker.gates)),
              mock.patch.object(cloud_gate, 'start_reconcile_service') as reconcile, redirect_stderr(StringIO())):
            self.assertFalse(self.worker.cleanup(self.folder))
            pending, = self.book.read_snapshot().gate_reservations
            self.assertIsInstance(pending.state, ledger.GateLaunchPending)
            self.assertTrue(ledger.gate_is_open(pending))
            reconcile.assert_not_called()

            discovered = True
            self.assertFalse(self.worker.cleanup(self.folder))
            reconcile.assert_called_once()

        pending, = self.book.read_snapshot().gate_reservations
        targets = ledger.GateCleanupTargets(self.fake.region, ('i-uncertain',))
        self.assertEqual(pending.cleanup, ledger.GateCleanupPending(targets))
        self.assertTrue(ledger.gate_is_open(pending))
        self.assertEqual(self.fake.instances['i-uncertain'], 'running')
        self.fake.unconfirmed = False
        self.worker.gates.reconcile()
        settled, = self.book.read_snapshot().gate_reservations
        self.assertEqual(settled.state, ledger.GateTerminated(int(self.fake.now), 'i-uncertain'))

    def prepare_regional_trials(self) -> tuple[str, str]:
        override_fixture_settings(conf.path('cloud_gate'), '# whole: 1..\nhana_gpu_runs_per_region=1')
        self.folder = self.folder.rename(self.folder.with_name('a' * 32))
        claim = self.prepare_assigned_trial()
        earlier = 'b' * 32
        held_region, free_region = self.fake.region, 'us-east-2'
        size = 'g6.2xlarge'
        self.fake.quotas = {held_region: 8, free_region: 8}
        self.fake.live_prices = {(held_region, size): Decimal('.18'), (free_region, size): Decimal('.22')}
        paths = claim_state.state_paths('hana-gpu')
        paths.claims.mkdir(parents=True)
        owner = process_start.process_start(os.getpid())
        assert isinstance(owner, process_start.Started), owner
        for trial_id, region in ((claim, ''), (earlier, held_region)):
            trial.write_json(paths.claims / f'{trial_id}.json', {'claim_id': trial_id, 'episode': trial_id, 'attempt': trial_id,
                'pid': os.getpid(), 'proc_start': owner.start, 'submitting_session': '', 'what': 'Hana GPU nextest',
                'worktree': str(self.root), 'since': datetime.now(UTC).isoformat(), 'remote_host': 'hana-gpu',
                'gpu_region': region})
        return claim, earlier

    def test_prepare_can_start_while_a_regional_trial_holds_its_folder(self) -> None:
        _, earlier = self.prepare_regional_trials()
        root = aws_config.gpu_trial_root()
        running = root / earlier
        running.mkdir()
        folder = root / 'comparison'
        with (trial.held_trial(running), mock.patch.object(trial, 'prepare_locked') as prepare,
              redirect_stderr(StringIO())):
            trial.prepare(self.root, 'a' * 40, folder)
            prepare.assert_called_once_with(self.root, 'a' * 40, folder)
            self.assertTrue(running.is_dir())
            self.assertTrue(folder.is_dir())

    def test_pinned_prepare_checks_only_the_requested_regions_claims(self) -> None:
        _, earlier = self.prepare_regional_trials()
        root = aws_config.gpu_trial_root()
        running = root / earlier
        running.mkdir()
        requested = 'c' * 32
        folder = root / requested
        launch = trial.AssignedHanaGpuLaunch(requested, lambda: None)
        request = trial.HanaGpuRequest(('--test', 'shader_variants'), ('g6.2xlarge',), Pinned(self.fake.region))
        with (trial.held_trial(running),
              mock.patch.object(trial, 'prepare_locked', side_effect=ValueError('fixture prepared')) as prepare):
            with self.assertRaisesRegex(ValueError, f'The Hana GPU region {self.fake.region} is busy'):
                _ = trial.run_nextest(self.root, 'a' * 40, request, launch=launch)
            prepare.assert_not_called()
            self.assertFalse(folder.exists())

            free = replace(request, region=Pinned('us-east-2'))

            def prepare_in_free_region(_repo: Path, _commit: str, _folder: Path, _request: trial.HanaGpuRequest,
                                       _fallback: ExitStack) -> None:
                with exclusive(root / 'controller.lock', wait=False) as lock:
                    self.assertIs(lock, LockResult.ACQUIRED)
                raise ValueError('fixture prepared')

            prepare.side_effect = prepare_in_free_region
            with self.assertRaisesRegex(ValueError, 'fixture prepared'):
                _ = trial.run_nextest(self.root, 'a' * 40, free, launch=launch)
            prepare.assert_called_once_with(self.root, 'a' * 40, folder, free, mock.ANY)

    def test_dead_prebooking_claim_releases_only_after_the_worker_ends(self) -> None:
        claim, booked = self.prepare_regional_trials()
        paths = claim_state.state_paths('hana-gpu')
        path = paths.claims / f'{claim}.json'
        trial.write_json(path, {**gpu_trial_records.read_json(path), 'gpu_region': self.fake.region, 'cleanup_pending': True})
        controller = self.state / 'gpu-size-trial'

        def held_ids() -> set[str]:
            with claim_state.locked(paths.lock):
                return {held.record['claim_id'] for held in gpu_trial_records.live_gpu_claims(paths)}

        with mock.patch.object(target_config, 'ssh_target_state_directory', return_value=self.state):
            now = int(self.fake.clock())
            booking = ledger.GateReservation('live-box', now, now + 600, Decimal('.18'), Decimal(0),
                region=self.fake.region, instance_type='g6.2xlarge', mode='gpu-size-trial',
                trial=ledger.GateTrialBudget(booked, Decimal(6)))
            with trial.regional_gpu_controller(controller, booked):
                booked_path = paths.claims / f'{booked}.json'
                trial.write_json(booked_path, {**gpu_trial_records.read_json(booked_path), 'cleanup_pending': True})
                self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)
                self.book.resolve_gate(booking.attempt, ledger.GateRunning('i-running'))
            with trial.regional_gpu_controller(controller, claim):
                self.assertEqual(held_ids(), {claim, booked})
            self.assertEqual(held_ids(), {claim, booked})
            with mock.patch.object(gpu_trial_records, 'gpu_claim_owner_ended', return_value=True):
                with trial.regional_gpu_controller(controller, claim):
                    self.assertEqual(held_ids(), {claim, booked})
                self.assertFalse(gpu_trial_records.cleanup_receipt(self.folder).exists())
                self.assertEqual(held_ids(), {booked})
        self.assertFalse(path.exists())

    def test_regional_worker_requests_reconciliation_for_an_open_legacy_booking(self) -> None:
        claim, legacy = self.prepare_regional_trials()
        (claim_state.state_paths('hana-gpu').claims / f'{legacy}.json').unlink()
        size = 'g6.2xlarge'
        self.fake.quotas = {self.fake.region: 8, 'us-east-2': 8}
        self.fake.live_prices = {(self.fake.region, size): Decimal('.18'), ('us-east-2', size): Decimal('.22')}
        now = int(self.fake.clock())
        booking = ledger.GateReservation('legacy-box', now, now + 600, Decimal('.18'), Decimal(0),
            region=self.fake.region, instance_type=size, mode='gpu-size-trial',
            trial=ledger.GateTrialBudget(legacy, Decimal(6)))
        with control_lock(self.state / 'gpu-size-trial'):
            self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)
            self.book.resolve_gate(booking.attempt, ledger.GateRunning('i-legacy'))
        def start_reconcile() -> None:
            cloud_gate.GateWorker.start_reconcile(self.worker.gates)

        with (mock.patch.object(self.worker.gates, 'start_reconcile', new=start_reconcile),
              mock.patch.object(cloud_gate, 'start_reconcile_service') as start,
              redirect_stdout(StringIO()), self.assertRaisesRegex(ValueError, trial.EARLIER_GPU_BOOKING_OPEN)):
            self.worker.execute(self.folder, self.deployment, assigned=True)
        start.assert_called_once()
        self.assertEqual(self.fake.launch_requests, [])
        retained, = self.book.read_snapshot().gate_reservations
        self.assertEqual(retained.state, ledger.GateRunning('i-legacy'))
        self.assertEqual(retained.cleanup, ledger.GateCleanupPending(
            ledger.GateCleanupTargets(booking.region, ('i-legacy',))))
        self.assertFalse(trial.assigned_gpu_cleanup_pending(claim))

    def test_regional_worker_can_use_quota_freed_before_the_claim_lock(self) -> None:
        _, earlier = self.prepare_regional_trials()
        cheap, expensive = self.fake.region, 'us-east-2'
        size = 'g6.2xlarge'
        self.fake.quotas = {cheap: 8, expensive: 8}
        self.fake.live_prices = {(cheap, size): Decimal('.18'), (expensive, size): Decimal('.22')}
        self.fake.used_types[cheap] = (size,)
        paths = claim_state.state_paths('hana-gpu')
        select = self.worker.select_and_claim_gpu_offer

        def release_then_select(claim: str, request: trial.HanaGpuRequest,
                               offers: Sequence[trial.EligibleHanaGpuOffer], *,
                               excluded_regions: Sequence[str] = (),
                               refused_offers: Sequence[trial.RefusedHanaGpuOffer] = ()
                               ) -> trial.EligibleHanaGpuOffer | trial.NoEligibleHanaGpuOffer:
            with claim_state.locked(paths.lock):
                (paths.claims / f'{earlier}.json').unlink()
                self.fake.used_types[cheap] = ()
            return select(claim, request, offers, excluded_regions=excluded_regions, refused_offers=refused_offers)

        with (mock.patch.object(self.worker, 'select_and_claim_gpu_offer', new=release_then_select),
              redirect_stdout(StringIO())):
            self.worker.execute(self.folder, self.deployment, assigned=True)
        self.assertEqual([row[:3] for row in self.fake.launch_requests], [(cheap, size, cheap + 'a')])

    def test_assigned_worker_skips_a_held_region_and_cleans_only_its_own_booking(self) -> None:
        claim, earlier = self.prepare_regional_trials()
        held_region, free_region = self.fake.region, 'us-east-2'
        size = 'g6.2xlarge'
        paths = claim_state.state_paths('hana-gpu')
        now = int(self.fake.clock())
        reservation = ledger.GateReservation('earlier-attempt', now, now + 600, Decimal('.18'), Decimal(0),
            region=held_region, instance_type=size, mode='gpu-size-trial', trial=ledger.GateTrialBudget(earlier, Decimal(6)))
        self.assertIsInstance(self.book.reserve_gate(self.settings, reservation), ledger.GateReserved)
        self.book.resolve_gate(reservation.attempt, ledger.GateRunning('i-earlier'))
        args = ['--directory', str(self.state), '--settings', str(self.settings), '--assigned']
        with (trial.regional_gpu_controller(self.state / 'gpu-size-trial', earlier),
              mock.patch.object(cloud_gate, 'GateWorker', return_value=self.worker.gates),
              mock.patch.object(trial, 'gate_deployment', return_value=self.deployment),
              redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors):
            self.assertEqual(trial.online_main(['--worker', str(self.folder), *args]), 0, errors.getvalue())
            self.assertEqual(trial.online_main(['--cleanup', str(self.folder), *args]), 0, errors.getvalue())
        self.assertEqual(gpu_trial_records.read_json(paths.claims / f'{claim}.json')['gpu_region'], free_region)
        self.assertEqual(gpu_trial_records.read_json(paths.claims / f'{earlier}.json')['gpu_region'], held_region)
        self.assertEqual([row[:3] for row in self.fake.launch_requests], [(free_region, size, free_region + 'a')])
        first, second = self.book.read_snapshot().gate_reservations
        self.assertEqual(first.state, ledger.GateRunning('i-earlier'))
        self.assertIsInstance(second.state, ledger.GateTerminated)

    def test_assigned_nextest_refuses_an_unconfirmed_cleanup_without_a_result(self) -> None:
        self.fake.lose_nextest_result = True
        with (redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors,
              self.assertRaisesRegex(ValueError, '^The Hana GPU box reached its stop time without a result')):
            _ = self.run_assigned_nextest_with_pending_cleanup('b' * 32)
        self.assertEqual(output.getvalue(), '')
        self.assertNotIn('end of the machine requested, not yet confirmed', errors.getvalue())

    def test_incomplete_nextest_result_stays_a_failure_with_cleanup_pending(self) -> None:
        self.fake.nextest_status = 'incomplete'
        with (redirect_stdout(StringIO()) as output, redirect_stderr(StringIO()) as errors,
              self.assertRaisesRegex(ValueError, '^GPU box termination remains unconfirmed; the next box cannot launch$')):
            _ = self.run_assigned_nextest_with_pending_cleanup('c' * 32, stale_complete_receipt=True)
        self.assertEqual(output.getvalue(), '')
        self.assertNotIn(trial.PENDING_END_NOTICE, errors.getvalue())

    def test_hana_nextest_lifetime_starts_after_offer_search_and_upload(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        started = int(self.fake.now)
        offered_zones = self.worker.offered_zones
        artifacts = self.worker.artifacts
        uploaded_at: list[int] = []

        def search(regional: dict[str, object], size: str) -> list[dict[str, object]]:
            self.fake.pause(30)
            return offered_zones(regional, size)

        def upload(folder: Path, online: dict[str, object]) -> None:
            self.assertNotIn('stop_at', gpu_trial_records.read_json(folder / 'online.json'))
            self.fake.pause(45)
            artifacts(folder, online)
            uploaded_at.append(int(self.fake.now))

        with (mock.patch.object(self.worker, 'offered_zones', new=search),
              mock.patch.object(self.worker, 'artifacts', new=upload)):
            code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
        self.assertEqual(code, 0, errors)
        booking, = self.book.read_snapshot().gate_reservations
        booked_at, = uploaded_at
        self.assertGreaterEqual(booked_at, started + 75)
        lifetime = cloud_gate.settings().whole('hana_gpu_lifetime_minutes') * 60
        stop_at = booked_at + lifetime
        self.assertEqual(booking.expires, stop_at + trial.HANA_EXPIRY_MARGIN_SECONDS)
        box = gpu_trial_records.gpu_box(aws_config.gpu_trial_root() / str(self.fake.manifest['trial']),
                            str(self.fake.manifest['trial']), size, booking.attempt)
        self.assertEqual(gpu_trial_records.read_json(box / 'request.json')['started'], booked_at)
        launch, = self.fake.launches
        tags = ledger.rows(ledger.rows(launch, 'TagSpecifications')[0], 'Tags')
        self.assertIn({'Key': 'ExpiresAt', 'Value': str(stop_at)}, tags)

    def test_hana_nextest_resumes_an_unbooked_trial_with_a_fresh_lifetime(self) -> None:
        claim = self.prepare_assigned_trial()
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        with (mock.patch.object(self.book, 'reserve_gate', side_effect=InterruptedError('before booking')),
              self.assertRaisesRegex(InterruptedError, 'before booking')):
            self.worker.run_trial(self.folder, self.deployment, self.fake.manifest)
        self.assertEqual(self.book.read_snapshot().gate_reservations, [])
        self.assertEqual(self.fake.launches, [])
        box = gpu_trial_records.gpu_box(self.folder, claim, size, gpu_trial_records.gpu_attempt_id(claim, size))
        stale_stop_at = ledger.instant(gpu_trial_records.read_json(box / 'request.json'), 'stop_at')
        path = self.folder / 'online.json'
        online = gpu_trial_records.read_json(path)
        online['stop_at'] = stale_stop_at
        trial.write_json(path, online)
        self.fake.now = stale_stop_at + 1

        self.execute()

        request = gpu_trial_records.read_json(box / 'request.json')
        lifetime = ledger.instant(online, 'lifetime_minutes') * 60
        stop_at = stale_stop_at + 1 + lifetime
        self.assertEqual(ledger.instant(request, 'stop_at'), stop_at)
        booking, = self.book.read_snapshot().gate_reservations
        self.assertEqual(booking.expires, stop_at + trial.HANA_EXPIRY_MARGIN_SECONDS)
        launch, = self.fake.launches
        tags = ledger.rows(ledger.rows(launch, 'TagSpecifications')[0], 'Tags')
        self.assertIn({'Key': 'ExpiresAt', 'Value': str(stop_at)}, tags)

    def test_hana_resume_refreshes_off_types_and_live_prices(self) -> None:
        first, second = self.fake.types
        home, remote, _ = conf.read('cloud_gate').words('spot_candidate_regions')
        self.fake.quotas = {home: 8, remote: 8}
        self.fake.live_prices = {(home, first): Decimal('.15'), (home, second): Decimal('.20'),
                                 (remote, first): Decimal('.30'), (remote, second): Decimal('.40')}
        with self.hana_run_fixture((first, second), ('--test', 'shader_variants')):
            with (mock.patch.object(self.book, 'reserve_gate', side_effect=InterruptedError('before booking')),
                  self.assertRaises(InterruptedError)):
                self.worker.run_trial(self.folder, self.deployment, self.fake.manifest)
            override_fixture_settings(conf.path('cloud_gate'), f'test_machines={first} gpu 8 off, {second} gpu 8')
            self.fake.live_prices[home, second] = Decimal('1.01')
            self.worker.run_trial(self.folder, self.deployment, self.fake.manifest)
        self.assertEqual([row[:2] for row in self.fake.launch_requests], [(remote, second)])

    def test_hana_retries_the_next_offer_when_the_price_rises_before_send(self) -> None:
        first, second = self.fake.types
        home = self.fake.region
        self.fake.live_prices = {(home, first): Decimal('.15'), (home, second): Decimal('.20')}
        artifacts = self.worker.artifacts

        def upload(folder: Path, online: dict[str, object]) -> None:
            artifacts(folder, online)
            self.fake.live_prices[home, first] = Decimal('1.01')

        with mock.patch.object(self.worker, 'artifacts', new=upload):
            code, _, errors = self.nextest_cli((first, second), ('--test', 'shader_variants'))
        self.assertEqual(code, 0, errors)
        self.assertEqual([row[:2] for row in self.fake.launch_requests], [(home, second)])

    def test_legacy_upload_without_bundle_sizes_refuses_a_cross_region_launch(self) -> None:
        _ = self.prepare_assigned_trial()
        home, remote, _ = conf.read('cloud_gate').words('spot_candidate_regions')
        size = 'g6.2xlarge'
        self.fake.quotas = {remote: 8}
        self.fake.live_prices = {(remote, size): Decimal('.44')}
        with (mock.patch.object(self.book, 'reserve_gate', side_effect=InterruptedError('before booking')),
              self.assertRaisesRegex(InterruptedError, 'before booking')):
            self.worker.run_trial(self.folder, self.deployment, self.fake.manifest)
        path = self.folder / 'online.json'
        online = gpu_trial_records.read_json(path)
        self.assertTrue(online['uploaded'])
        del online['bundle_sizes']
        online['guest_sha256'] = '0' * 64
        trial.write_json(path, online)

        with self.assertRaisesRegex(ValueError, 'The uploaded GPU bundle has no saved sizes'):
            self.worker.run_trial(self.folder, self.deployment, self.fake.manifest)
        self.assertEqual(self.book.read_snapshot().gate_reservations, [])
        self.assertEqual(self.fake.launches, [])
        replaced = gpu_trial_records.read_json(path)
        self.assertNotEqual(replaced['payload_sha256'], online['payload_sha256'])
        self.assertNotIn('bundle_sizes', replaced)
        self.fake.quotas[home] = 8
        self.fake.live_prices[home, size] = Decimal('.44')
        replaced.update(region=home, selected_zone=home + 'a', guest_sha256='0' * 64)
        trial.write_json(path, replaced)
        trial.remove_run_inputs(self.folder, self.fake.now, trial.validate_prepared(self.folder).identity)
        self.worker.execute(self.folder, self.deployment)
        self.assertEqual([(region, launched_size) for region, launched_size, _, _ in self.fake.launch_requests],
                         [(home, size)])
        active = gpu_trial_records.read_json(path)
        self.assertNotIn('bundle_sizes', active)
        self.assertNotEqual(active['guest_sha256'], replaced['guest_sha256'])

    def test_gpu_export_timeout_keeps_its_type(self) -> None:
        reader = s3_presign.Reader(self.worker.gates.api, mock.Mock(side_effect=trial.GpuAwsTimeout('secret')))
        with self.assertRaises(trial.GpuAwsTimeout) as error:
            _ = reader.download('bucket', 'key', self.folder / 'result')
        self.assertNotIn('secret', str(error.exception))
        self.assertIsNone(error.exception.__context__)

    def test_hana_resume_uses_the_uploaded_bucket_region_for_signing_and_transfer(self) -> None:
        self.fake.session_token = 'fixture-session'
        _ = self.prepare_assigned_trial()
        rate = Decimal('.02')
        override_fixture_settings(conf.path('cloud_gate'), f'# range: 0..\ngpu_size_trial.transfer_usd_per_gb={rate}')
        bucket_region = self.worker.gates.api.region
        _, remote, _ = conf.read('cloud_gate').words('spot_candidate_regions')
        self.fake.quotas = {remote: 8}
        self.fake.live_prices = {(remote, 'g6.2xlarge'): Decimal('.44')}
        with (mock.patch.object(self.book, 'reserve_gate', side_effect=InterruptedError('before booking')),
              self.assertRaisesRegex(InterruptedError, 'before booking')):
            self.worker.run_trial(self.folder, self.deployment, self.fake.manifest)

        self.replace('region', remote)
        path = self.folder / 'online.json'
        prior = gpu_trial_records.read_json(path)
        prior['guest_sha256'] = '0' * 64
        trial.write_json(path, prior)
        from scripts.aws_target.test_cloud_gate import S3Reply
        gates = self.worker.gates
        api = gates.api.in_region(remote)
        reader = s3_presign.Reader(api, gates.artifacts.credentials)
        targets: list[str] = []

        def request(method: str, target: str) -> None:
            self.assertEqual(method, 'GET')
            targets.append(target)

        def response() -> S3Reply:
            return S3Reply(200, self.fake.objects[urlsplit(targets[-1]).path.lstrip('/')])

        connection = mock.Mock(host=f'fixture-bucket.s3.{bucket_region}.amazonaws.com', request=request, getresponse=response)
        with (mock.patch.object(gates, 'api', api), mock.patch.object(gates, 'artifacts', reader),
              mock.patch.object(s3_presign, 'HTTPSConnection', return_value=connection) as connect):
            self.worker.run_trial(self.folder, self.deployment, self.fake.manifest)
        self.assertTrue(targets)
        for target in targets:
            scope, = parse_qs(urlsplit(target).query)['X-Amz-Credential']
            self.assertEqual(scope.split('/')[2], bucket_region)
        for call in connect.call_args_list:
            self.assertEqual(call.args[0], f'fixture-bucket.s3.{bucket_region}.amazonaws.com')

        booking, = self.book.read_snapshot().gate_reservations
        self.assertEqual(booking.region, remote)
        online = gpu_trial_records.read_json(self.folder / 'online.json')
        sizes = ledger.mapping(online['bundle_sizes'])
        size_bytes = sum(ledger.nonnegative_integer(sizes, name)
                         for name in ('closure.export', 'payload.tar', 'source.tar', 'cargo-home.tar'))
        self.assertEqual(booking.gpu_bundle_transfer,
                         ledger.GpuBundleTransfer(size_bytes, size_bytes * rate / 10**9))
        self.assertEqual(online.get('bucket_region'), bucket_region)
        self.assertNotEqual(online['request_keys'], prior['request_keys'])
        launch, = self.fake.launches
        user_data = ledger.text(launch, 'UserData')
        download = next(line for line in user_data.splitlines() if line.startswith('download closure.export '))
        url = next(word for word in shlex.split(download) if word.startswith('https://'))
        self.assertEqual(urlsplit(url).hostname, f'fixture-bucket.s3.{bucket_region}.amazonaws.com')

    def test_hana_offer_checks_used_quota_and_rechecks_after_upload(self) -> None:
        size = 'g6.2xlarge'
        first, second, third = conf.read('cloud_gate').words('spot_candidate_regions')
        self.fake.quotas = {first: 8, second: 8}
        self.fake.used_types[first] = ('g6.xlarge',)
        self.fake.live_prices = {(first, size): Decimal('.2'), (second, size): Decimal('.4')}
        upload = self.worker.artifacts
        for changes, refusal, fallback in (
                ('price', 'above the cap', ''),
                ('usage', 'available Spot quota', ''),
                ('price', 'above the cap', 'next offer'),
                ('usage', 'available Spot quota', 'next round')):
            with self.subTest(changes=changes, fallback=fallback):
                launches = len(self.fake.launches)
                booking_start = len(self.book.read_snapshot().gate_reservations)
                candidate_changed = False
                if fallback == 'next offer':
                    self.fake.quotas[third] = 8
                    self.fake.live_prices[third, size] = Decimal('.5')

                def change_offer(folder: Path, online: dict[str, object]) -> None:
                    nonlocal candidate_changed
                    upload(folder, online)
                    if candidate_changed:
                        return
                    self.assertEqual(online['region'], second)
                    candidate_changed = True
                    if changes == 'price':
                        self.fake.live_prices[second, size] = Decimal('1.1')
                    else:
                        self.fake.used_types[second] = ('g6.xlarge',)

                def pause(seconds: float) -> None:
                    if fallback == 'next round':
                        self.assertEqual(seconds, conf.read('cloud_gate').whole('hana_gpu_capacity_retry_s'))
                        _ = self.fake.used_types.pop(second)
                    self.fake.pause(seconds)

                with (mock.patch.object(self.worker, 'artifacts', new=change_offer),
                      mock.patch.object(self.worker.gates, 'pause', new=pause)):
                    code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
                bookings = self.book.read_snapshot().gate_reservations[booking_start:]
                self.assertIsInstance(bookings[0].state, ledger.GateAbsent)
                if fallback:
                    self.assertEqual(code, 0, errors)
                    launched, = self.fake.launch_requests[launches:]
                    self.assertEqual(launched[0], third if fallback == 'next offer' else second)
                    self.assertIsInstance(bookings[-1].state, ledger.GateTerminated)
                    self.assertEqual(bookings[0].expires, bookings[-1].expires)
                else:
                    self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT)
                    self.assertIn(refusal, errors)
                    self.assertEqual(self.fake.launches[launches:], [])
                    self.assertTrue(all(isinstance(row.state, ledger.GateAbsent) for row in bookings))
                self.fake.live_prices[second, size] = Decimal('.4')
                _ = self.fake.used_types.pop(second, None)
                _ = self.fake.quotas.pop(third, None)
                _ = self.fake.live_prices.pop((third, size), None)

    def test_hana_quota_counts_pending_and_running_instances_with_scaler_reads(self) -> None:
        first, second, _third = conf.read('cloud_gate').words('spot_candidate_regions')
        self.fake.spot_cpu_options = {
            'c7a.xlarge': {'CoreCount': 4, 'ThreadsPerCore': 1},
            'm7a.xlarge': {'CoreCount': 4, 'ThreadsPerCore': 1},
            't3.micro': {'CoreCount': 1, 'ThreadsPerCore': 2},
            'm5.2xlarge': {'CoreCount': 2, 'ThreadsPerCore': 2},
        }
        self.fake.spot_default_vcpus = {'m4.large': 2, 'c4.8xlarge': 36}
        for size, first_quota, second_quota, running, pending, excluded, price, quota_code, reads in (
            ('g6.2xlarge', 20, 8, 'g6.xlarge', 'vt1.3xlarge', (), '.4', 'L-3819A6DF', []),
            ('c7a.4xlarge', 20, 16, 'c7a.xlarge', 'm7a.xlarge',
             ('g6.xlarge', 'vt1.3xlarge', 'p5.48xlarge', 'x2idn.16xlarge',
              'dl1.24xlarge', 'inf2.xlarge', 'trn1.32xlarge'), '.24', 'L-34B43A08', []),
            ('c7a.4xlarge', 21, 16, 't3.micro', 'm7a.xlarge', (), '.24', 'L-34B43A08', []),
            ('c7a.4xlarge', 20, 16, 'm4.large', 'c5.metal', (), '.24', 'L-34B43A08',
             [(first, ('c5.metal', 'm4.large'))]),
            ('c7a.4xlarge', 20, 16, 'm5.2xlarge', '', (), '.24', 'L-34B43A08', []),
            ('c7a.4xlarge', 48, 16, 'c4.8xlarge', '', (), '.24', 'L-34B43A08', [(first, ('c4.8xlarge',))]),
        ):
            with self.subTest(size=size, running=running):
                self.fake.quotas = {first: first_quota, second: second_quota}
                self.fake.used_types = {first: (running,), second: excluded}
                self.fake.pending_types = {first: (pending,)} if pending else {}
                self.fake.live_prices = {(first, size): Decimal('.2'), (second, size): Decimal(price)}
                self.fake.quota_reads.clear()
                self.fake.instance_type_reads.clear()
                previous = len(self.book.read_snapshot().gate_reservations)
                if size == 'g6.2xlarge':
                    code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
                    self.assertEqual(code, 0, errors)
                else:
                    request = trial.HanaGpuRequest(('--workspace',), (size,), step=trial.CargoStep('check'))
                    with self.hana_run_fixture(request.instance_types, request.arguments, step=request.step):
                        result = trial.run_nextest(self.root, 'a' * 40, request)
                    self.assertEqual(result.exit_code, 0)
                booking, = self.book.read_snapshot().gate_reservations[previous:]
                self.assertEqual(booking.region, second)
                self.assertEqual(self.fake.launches[-1]['InstanceType'], size)
                self.assertEqual(self.fake.quota_reads, [(region, quota_code)
                    for region in (first, second, _third, second)])
                self.assertEqual(self.fake.instance_type_reads, reads)
                self.assertNotIn('describe-spot-instance-requests', self.fake.events)

    def test_hana_expiry_reserves_each_async_attempt_and_retry_delay(self) -> None:
        size = 'g6.2xlarge'
        override_fixture_settings(conf.path('cloud_gate'), 'expiry_schedule_minutes=1\nexpiry_timeout_s=30')
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        started = int(self.fake.now)
        code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
        self.assertEqual(code, 0, errors)
        launch, = self.fake.launches
        booking, = self.book.read_snapshot().gate_reservations
        tag_spec = ledger.rows(launch, 'TagSpecifications')[0]
        tag_expiry = next(int(str(tag['Value'])) for tag in ledger.rows(tag_spec, 'Tags') if tag['Key'] == 'ExpiresAt')
        self.assertEqual(tag_expiry, started + 90 * 60)
        self.assertEqual(booking.expires, tag_expiry + 60 * 60 + 3 * 60 + 60 + 120 + 60)

    def test_hana_ranks_by_spot_and_books_the_selected_regions_extra_cost(self) -> None:
        size = 'g6.2xlarge'
        ohio = 'us-east-2'
        deployed = ledger.rows(self.deployment, 'regions')
        for region, gp3_rate, spot, compute, extra in (
            ('eu-south-2', 0.088, '.20', '0.523333', '0.050475'),
            ('eu-central-1', 0.086, '.4395', '1.150025', '0.049748'),
        ):
            with self.subTest(region=region):
                self.deployment['regions'] = [
                    dict(row, region=candidate, subnets=[{'id': 'subnet-fixture', 'zone': candidate + 'a'}])
                    for row, candidate in zip(deployed, (ohio, region))
                ]
                self.fake.quotas = {ohio: 8, region: 8}
                override_fixture_settings(conf.path('cloud_gate'),
                    f'spot_candidate_regions={ohio} {region}\n'
                    + 'gpu_size_trial_gp3_usd_per_gib_month_by_region=' + json.dumps({region: gp3_rate}) + '\n')
                self.fake.live_prices = {(ohio, size): Decimal('.44'), (region, size): Decimal(spot)}

                code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))

                self.assertEqual(code, 0, errors)
                booking = self.book.read_snapshot().gate_reservations[-1]
                self.assertEqual(booking.region, region)
                self.assertIsInstance(booking.state, ledger.GateTerminated)
                self.assertEqual(self.fake.launch_requests[-1][:3], (region, size, region + 'a'))
                self.assertEqual(f'{booking.allowance_usd:.6f}', extra)
                path = aws_config.gpu_trial_root() / ledger.text(self.fake.manifest, 'trial') / 'online.json'
                ranked = ledger.rows(gpu_trial_records.read_json(path), 'ranked_offers')
                self.assertEqual([(ledger.text(row, 'region'), f'{Decimal(ledger.text(row, "estimated_total_usd")):.6f}')
                                  for row in ranked], [(region, compute), (ohio, '1.151333')])

    def test_hana_offer_selector_names_selection_and_no_eligible_offer(self) -> None:
        size = 'g6.2xlarge'
        spot_price = Decimal('.44')
        self.fake.live_prices = {(self.fake.region, size): spot_price}
        prices = {size: Decimal('.98')}

        def select(offers: dict[str, Decimal], excluded_regions: Sequence[str] = ()
                   ) -> trial.EligibleHanaGpuOffer | trial.NoEligibleHanaGpuOffer:
            ranked = self.worker.select_nextest_offer(self.deployment, offers, lifetime_minutes=90,
                request=trial.HanaGpuRequest(('--test', 'shader_variants'), (size,)))
            if isinstance(ranked, trial.NoEligibleHanaGpuOffer):
                return ranked
            return trial.next_hana_gpu_offer(ranked, excluded_regions=excluded_regions)

        selected = select(prices)
        self.assertIsInstance(selected, trial.EligibleHanaGpuOffer)
        assert isinstance(selected, trial.EligibleHanaGpuOffer)
        self.assertEqual(selected.region, self.fake.region)
        self.assertEqual(selected.instance_type, size)
        self.assertEqual(selected.zone, self.fake.region + 'a')
        self.assertEqual(f'{selected.estimated_total_usd:.6f}', '1.151333')
        self.assertIsInstance(select(prices, [self.fake.region]), trial.NoEligibleHanaGpuOffer)
        self.assertIsInstance(select({}), trial.NoEligibleHanaGpuOffer)

    def test_hana_retries_in_another_region_after_a_spot_quota_refusal(self) -> None:
        first, second, _third = conf.read('cloud_gate').words('spot_candidate_regions')
        self.add_nextest_zone(first + 'b')
        upload = self.worker.artifacts
        for size, vcpus, next_zone_price, next_region_price, refusal_event, launch_regions, inputs in (
            ('g6.2xlarge', 8, '.3', '.4', 'run-instances', [first, second], 'home'),
            ('c7a.4xlarge', 16, '.22', '.24', 'describe-instance-types', [second], 'home'),
            ('c7a.4xlarge', 16, '.22', '.24', 'describe-instance-types', [second], 'interrupted cleanup'),
            ('c7a.4xlarge', 16, '.22', '.24', 'describe-instance-types', [second], 'regional'),
        ):
            with self.subTest(refusal=refusal_event, inputs=inputs):
                self.fake.allow_regional_buckets = inputs != 'home'
                self.fake.quotas = {first: vcpus, second: vcpus}
                self.fake.zone_prices[first, size] = {first + 'a': Decimal('.2'), first + 'b': Decimal(next_zone_price)}
                self.fake.live_prices[second, size] = Decimal(next_region_price)
                self.fake.events.clear()
                self.fake.launch_requests.clear()
                self.fake.objects.clear()
                put_start = len(self.fake.put_locations)
                self.fake.instance_type_reads.clear()
                booking_start = len(self.book.read_snapshot().gate_reservations)
                if refusal_event == 'run-instances':
                    self.fake.launch_errors[first, size] = (
                        'An error occurred (MaxSpotInstanceCountExceeded) when calling the RunInstances operation: fixture')
                    code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
                    self.assertEqual(code, 0, errors)
                else:
                    def deny_lookup_after_upload(folder: Path, online: dict[str, object]) -> None:
                        upload(folder, online)
                        if online['region'] == first:
                            self.fake.used_types[first] = ('c5.metal',)
                            self.fake.denied_instance_type_regions.add(first)
                            if inputs == 'interrupted cleanup':
                                prepared = trial.validate_prepared(folder)
                                save = cloud_gate.save

                                def stop_before_receipt(path: Path, row: dict[str, object]) -> None:
                                    if path.name == 'inputs-removed.json':
                                        raise KeyboardInterrupt('The inputs are removed')
                                    save(path, row)

                                with (mock.patch.object(cloud_gate, 'save', new=stop_before_receipt),
                                      self.assertRaisesRegex(KeyboardInterrupt, 'The inputs are removed')):
                                    trial.remove_run_inputs(folder, self.fake.now, prepared.identity)

                    request = trial.HanaGpuRequest(('--workspace',), (size,), step=trial.CargoStep('check'))
                    with (self.hana_run_fixture(request.instance_types, request.arguments, step=request.step),
                          mock.patch.object(self.worker, 'artifacts', side_effect=deny_lookup_after_upload),
                          mock.patch.dict(self.fake.used_types),
                          mock.patch.object(self.fake, 'denied_instance_type_regions', set[str]())):
                        result = trial.run_nextest(self.root, 'a' * 40, request)
                    self.assertEqual(result.exit_code, 0)
                    self.assertEqual(self.fake.instance_type_reads, [(first, ('c5.metal',))])
                self.assertEqual([request[0] for request in self.fake.launch_requests], launch_regions)
                refusal = self.fake.events.index(refusal_event)
                self.assertEqual(self.fake.events[:refusal].count('describe-instance-type-offerings'), 2)
                retry_events = self.fake.events[refusal + 1:]
                self.assertNotIn('describe-instance-type-offerings', retry_events)
                self.assertEqual(retry_events.count('describe-spot-price-history'), 1)
                self.assertEqual([event for event in retry_events if event.startswith('get-service-quota:')],
                                 ['get-service-quota:' + second])
                refused, launched = self.book.read_snapshot().gate_reservations[booking_start:]
                self.assertEqual((refused.region, launched.region), (first, second))
                self.assertNotEqual(refused.attempt, launched.attempt)
                self.assertIsInstance(refused.state, ledger.GateAbsent)
                self.assertIsInstance(launched.state, ledger.GateTerminated)
                if inputs == 'regional':
                    trial_id = ledger.text(self.fake.manifest, 'trial')
                    bucket = 'cloud-claude-gate-fixture-deployment-' + second
                    self.assertIn((second, bucket, f'requests/gpu-size-trial/{trial_id}/payload.tar'),
                                  self.fake.put_locations[put_start:])
                    online = gpu_trial_records.read_json(aws_config.gpu_trial_root() / trial_id / 'online.json')
                    self.assertEqual((online['bucket'], online['bucket_region']), (bucket, second))
                else:
                    self.assertEqual(self.fake.events.count('put-object'), 5)
                    self.assertNotIn('put-object', retry_events)
                self.assertNotIn('describe-spot-instance-requests', self.fake.events)

                if refusal_event != 'run-instances':
                    continue
                self.fake.launch_errors[second, size] = (
                    'An error occurred (InsufficientInstanceCapacity) when calling the RunInstances operation: fixture')
                event_start = len(self.fake.events)
                request_start = len(self.fake.launch_requests)

                def restore_capacity(seconds: float) -> None:
                    if seconds == conf.read('cloud_gate').whole('hana_gpu_capacity_retry_s'):
                        del self.fake.launch_errors[second, size]
                    self.fake.pause(seconds)

                with mock.patch.object(self.worker.gates, 'pause', new=restore_capacity):
                    code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
                self.assertEqual(code, 0, errors)
                self.assertEqual([request[0] for request in self.fake.launch_requests[request_start:]],
                                 [first, second, second])
                events = self.fake.events[event_start:]
                self.assertNotIn('get-service-quota:' + first, events[events.index('run-instances') + 1:])

        size = 'g6.2xlarge'
        self.fake.allow_regional_buckets = False
        ohio, frankfurt = second, 'eu-central-1'
        self.fake.quotas = {first: 8, ohio: 8, frankfurt: 8}
        regions = ledger.rows(self.deployment, 'regions')
        ohio_record = next(row for row in regions if row['region'] == ohio)
        self.deployment['regions'] = [*regions, dict(ohio_record, region=frankfurt,
                                                    subnets=[{'id': 'subnet-fixture', 'zone': frankfurt + 'a'}])]
        self.fake.live_prices[frankfurt, size] = self.fake.live_prices[ohio, size]
        self.fake.live_prices[ohio, size] = Decimal('.2')
        _ = self.prepare_assigned_trial()
        override_fixture_settings(conf.path('cloud_gate'), f'spot_candidate_regions={ohio} {frankfurt}\n')
        for cleanup_mode, refusal in (('worker', 'MaxSpotInstanceCountExceeded'), ('--cleanup', 'InsufficientInstanceCapacity')):
            with self.subTest(cleanup=cleanup_mode), tempfile.TemporaryDirectory(dir=aws_config.gpu_trial_root()) as directory:
                folder = Path(directory)
                _ = shutil.copytree(self.folder, folder, dirs_exist_ok=True)
                manifest = dict(self.fake.manifest, trial=folder.name)
                trial.write_json(folder / 'manifest.json', manifest)
                requests_before = len(self.fake.launch_requests)
                launch_errors = {
                    (ohio, size): f'An error occurred ({refusal}) when calling the RunInstances operation: fixture',
                    (frankfurt, size): self.fake.launch_errors[first, size],
                }
                def reach_stop_at_retry(seconds: float) -> None:
                    self.assertEqual(seconds, conf.read('cloud_gate').whole('hana_gpu_capacity_retry_s'))
                    online = gpu_trial_records.read_json(folder / 'online.json')
                    self.fake.now = ledger.instant(online, 'stop_at')

                with (mock.patch.dict(self.fake.launch_errors, launch_errors),
                      mock.patch.object(self.worker.gates, 'pause', new=reach_stop_at_retry),
                      redirect_stdout(StringIO())):
                    with self.assertRaisesRegex((AwsUnavailable, ValueError), 'MaxSpotInstanceCountExceeded'):
                        if cleanup_mode == 'worker':
                            self.worker.execute(folder, self.deployment)
                        else:
                            self.worker.run_trial(folder, self.deployment, manifest)
                self.assertEqual([row[0] for row in self.fake.launch_requests[requests_before:]], [ohio, frankfurt])
                if cleanup_mode == '--cleanup':
                    cleanup = ['--cleanup', str(folder), '--directory', str(self.state), '--settings', str(self.settings)]
                    with mock.patch.object(trial, 'AwsCli', return_value=self.worker.gates.api):
                        self.assertEqual(trial.online_main(cleanup), 0)
                self.assertEqual([entry.name for entry in folder.iterdir() if entry.name in trial.RUN_INPUT_NAMES], [])

        with self.subTest(case='The retry bucket fails setup'):
            override_fixture_settings(conf.path('cloud_gate'), f'spot_candidate_regions={first} {frankfurt}\n')
            trial.write_json(self.root / 'targets/aws/gate-deployment.json', self.deployment)
            second = frankfurt
            self.fake.allow_regional_buckets = True
            cleanup = ['--cleanup', str(self.folder), '--directory', str(self.state), '--settings', str(self.settings)]
            save = cloud_gate.save

            def stop_after_refusal(path: Path, row: dict[str, object]) -> None:
                save(path, row)
                if path.name == 'result.json' and 'quota_refusal' in row:
                    raise KeyboardInterrupt('The EC2 refusal is saved')

            with mock.patch.object(cloud_gate, 'save', stop_after_refusal):
                with self.assertRaisesRegex(KeyboardInterrupt, 'The EC2 refusal is saved'):
                    self.execute()
            with mock.patch.object(trial, 'AwsCli', return_value=self.worker.gates.api):
                self.assertEqual(trial.online_main(cleanup), 0)
            self.assertEqual(gpu_trial_records.read_json(self.folder / 'online.json')['region'], first)
            self.assertEqual((self.folder / 'closure.export').read_bytes(), b'fixture closure.export')
            self.assertTrue((self.folder / 'cargo-home').is_dir())

            self.fake.bucket_policy_errors.add(second)
            with self.assertRaisesRegex(AwsUnavailable, 'put-bucket-policy: SlowDown'):
                self.execute()

            with mock.patch.object(trial, 'AwsCli', return_value=self.worker.gates.api):
                self.assertEqual(trial.online_main(cleanup), 0)
            online = gpu_trial_records.read_json(self.folder / 'online.json')
            self.assertEqual((online['bucket'], online['region']), ('fixture-bucket', second))
            self.assertEqual((self.folder / 'closure.export').read_bytes(), b'fixture closure.export')
            self.assertTrue((self.folder / 'cargo-home').is_dir())
            self.assertFalse((self.folder / 'inputs-removed.json').exists())

            self.fake.bucket_policy_errors.remove(second)
            self.execute()
            receipt = gpu_trial_records.read_json(self.folder / 'online-result.json')
            self.assertEqual(receipt['status'], 'complete')
            self.assertEqual(self.fake.launch_requests[-1][0], second)
            self.assertTrue((self.folder / 'inputs-removed.json').is_file())

    def add_nextest_zone(self, zone: str) -> None:
        regional = next(row for row in ledger.rows(self.deployment, 'regions') if row['region'] == self.fake.region)
        subnet = 'subnet-' + zone
        regional['subnets'] = [*ledger.rows(regional, 'subnets'), {'id': subnet, 'zone': zone}]
        self.fake.subnet_zones[subnet] = zone

    def test_hana_retries_the_next_offer_after_a_capacity_refusal(self) -> None:
        region = self.fake.region
        first, second = 'g4dn.2xlarge', 'g6.2xlarge'
        zone_a, zone_b = region + 'a', region + 'b'
        self.add_nextest_zone(zone_b)
        self.fake.zone_prices = {
            (region, first): {zone_a: Decimal('.2'), zone_b: Decimal('.3')},
            (region, second): {zone_a: Decimal('.4')},
        }
        cheapest, next_zone, next_type = (first, zone_a), (first, zone_b), (second, zone_a)
        refusal = 'An error occurred (InsufficientInstanceCapacity) when calling the RunInstances operation: fixture'
        upload = self.worker.artifacts
        cases = (
            ('next zone', (cheapest,), (next_zone,), 0, False),
            ('next type', (cheapest, next_zone), (next_type,), 0, False),
            ('no offer left', (cheapest, next_zone, next_type), (), 0, False),
            ('shorter poll window', (cheapest,), (next_zone,), 600, False),
            ('capacity returns', (cheapest, next_zone, next_type), (next_type,), 0, True),
        )
        for name, refused_offers, launched_offers, retry_delay, retry_round in cases:
            with self.subTest(case=name):
                self.fake.objects.clear()
                self.fake.launch_errors.clear()
                for size, zone in refused_offers:
                    self.fake.launch_errors[region, size, zone] = refusal
                request_start = len(self.fake.launch_requests)
                booking_start = len(self.book.read_snapshot().gate_reservations)
                event_start = len(self.fake.events)
                uploads = self.fake.events.count('put-object')
                initial_prices = {offer: self.fake.zone_prices[region, offer].copy() for offer in (first, second)}
                capacity_pauses: list[float] = []
                interval = conf.read('cloud_gate').whole('hana_gpu_capacity_retry_s')
                expected_pause = interval if launched_offers else 5

                def upload_after_refusal(folder: Path, online: dict[str, object]) -> None:
                    upload(folder, online)
                    if not launched_offers and online['types'] == [second]:
                        self.fake.now = ledger.instant(online, 'stop_at') - expected_pause
                    if retry_delay and online['selected_zone'] == zone_b:
                        self.fake.pause(retry_delay)
                        override_fixture_settings(conf.path('cloud_gate'),
                            'gpu_size_trial_gp3_usd_per_gib_month_by_region=' + json.dumps({region: 0.111}))

                def pause(seconds: float) -> None:
                    if seconds == expected_pause and (retry_round or not launched_offers):
                        capacity_pauses.append(seconds)
                        bookings = self.book.read_snapshot().gate_reservations[booking_start:]
                        self.assertTrue(all(isinstance(row.state, ledger.GateAbsent) for row in bookings))
                        if retry_round:
                            self.fake.launch_errors.clear()
                            self.fake.zone_prices[region, second][zone_a] = Decimal('.1')
                    self.fake.pause(seconds)

                with (mock.patch.object(self.worker, 'artifacts', new=upload_after_refusal),
                      mock.patch.object(self.worker.gates, 'pause', new=pause)):
                    code, _, errors = self.nextest_cli((first, second), ('--test', 'shader_variants'))
                for size, prices in initial_prices.items():
                    self.fake.zone_prices[region, size] = prices

                self.assertEqual(code, 0 if launched_offers else trial.NEXTEST_INFRASTRUCTURE_EXIT, errors)
                requests = self.fake.launch_requests[request_start:]
                self.assertEqual([request[:3] for request in requests],
                                 [(region, *offer) for offer in (*refused_offers, *launched_offers)])
                first_launch = self.fake.events.index('run-instances', event_start)
                self.assertEqual(self.fake.events[event_start:first_launch].count('describe-instance-type-offerings'), 2)
                retry_events = self.fake.events[first_launch + 1:]
                extra_reads = 2 if retry_round else 0
                self.assertEqual(retry_events.count('describe-instance-type-offerings'), extra_reads)
                self.assertEqual(retry_events.count('describe-spot-price-history'), len(requests) - 1 + extra_reads)
                bookings = self.book.read_snapshot().gate_reservations[booking_start:]
                attempts = [booking.attempt for booking in bookings]
                self.assertEqual(attempts, [request[3] for request in requests])
                self.assertEqual(len(set(attempts)), len(requests))
                for booking in bookings[:len(refused_offers)]:
                    self.assertIsInstance(booking.state, ledger.GateAbsent)
                for booking in bookings[len(refused_offers):]:
                    self.assertIsInstance(booking.state, ledger.GateTerminated)
                if retry_delay:
                    refused, launched = bookings
                    self.assertEqual(launched.expires, refused.expires)
                    trial_id = ledger.text(self.fake.manifest, 'trial')
                    box = gpu_trial_records.gpu_box(aws_config.gpu_trial_root() / trial_id, trial_id, launched.instance_type, launched.attempt)
                    request = gpu_trial_records.read_json(box / 'request.json')
                    self.assertEqual(ledger.instant(request, 'stop_at') - ledger.instant(request, 'started'), 80 * 60)
                if not launched_offers:
                    self.assertIn('No Hana GPU Spot offer has capacity', errors)
                    for size, zone in refused_offers:
                        self.assertIn(f'{size} {zone} (InsufficientInstanceCapacity)', errors)
                refused_labels = [f'{region}/{zone}/{size} InsufficientInstanceCapacity' for size, zone in refused_offers]
                launched_labels = [f'{region}/{zone}/{size} Launched' for size, zone in launched_offers]
                timestamp = r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC'
                self.assertEqual(errors.count(' GPU capacity round '), 2 if retry_round else 1)
                if retry_round or not launched_offers:
                    tried = re.escape(', '.join(refused_labels))
                    outcome = 'GPU capacity round 1 ended with status no eligible offer'
                    self.assertRegex(errors, rf'(?m)^{timestamp} {outcome}\. Offers tried {tried}\.$')
                    self.assertEqual(capacity_pauses, [expected_pause])
                    self.assertEqual(len({booking.expires for booking in bookings}), 1)
                    trial_folder = aws_config.gpu_trial_root() / ledger.text(self.fake.manifest, 'trial')
                    progress = gpu_trial_records.read_json(trial_folder / 'capacity-round-1.json')
                    self.assertEqual([(row['instance_type'], row['zone'], row['code'])
                                      for row in ledger.rows(progress, 'offers')],
                                     [(size, zone, 'InsufficientInstanceCapacity') for size, zone in refused_offers])
                    ended_at = datetime.fromtimestamp(ledger.instant(progress, 'ended_at'), UTC)
                    self.assertIn(f'{ended_at:%Y-%m-%d %H:%M:%S UTC} {outcome}.', errors)
                    if retry_round:
                        progress = gpu_trial_records.read_json(trial_folder / 'capacity-round-2.json')
                        self.assertEqual([(row['instance_type'], row['zone'], row['code'])
                                          for row in ledger.rows(progress, 'offers')],
                                         [(next_type[0], next_type[1], 'Launched')])
                    prefix = trial.GPU_TRIAL_REQUEST_PREFIX + trial_folder.name + '/'
                    self.assertEqual([key for key in self.fake.put_keys if key.startswith(prefix)],
                                     [prefix + 'payload.tar', prefix + 'manifest.json'])
                    self.assertEqual(self.fake.events[event_start:first_launch].count('put-object'), 5)
                if launched_offers:
                    number = 2 if retry_round else 1
                    tried = re.escape(', '.join(launched_labels if retry_round else refused_labels + launched_labels))
                    outcome = f'GPU capacity round {number} ended with status launched'
                    self.assertRegex(errors, rf'(?m)^{timestamp} {outcome}\. Offers tried {tried}\.$')
                self.assertEqual(self.fake.events.count('put-object') - uploads, 5)

    def test_hana_resumes_after_a_saved_capacity_refusal(self) -> None:
        region = self.fake.region
        refused_region, unavailable_region = conf.read('cloud_gate').words('spot_candidate_regions')[1:]
        zone_a, zone_b = region + 'a', region + 'b'
        self.add_nextest_zone(zone_b)
        refusal = 'An error occurred (InsufficientInstanceCapacity) when calling the RunInstances operation: fixture'
        save = cloud_gate.save

        def interrupt_after_refusal(path: Path, fields: dict[str, object]) -> None:
            save(path, fields)
            if path.name == 'result.json' and 'InsufficientInstanceCapacity' in fields.values():
                raise InterruptedError('The fixture stops after saving the refusal')

        cases = (
            ('saved offers', True, False, 0, False, False, ''),
            ('older trial with a refusal', False, False, 1, False, False, ''),
            ('older trial with a running box and a result', False, True, 0, False, False, ''),
            ('saved offers with a legacy allowance', True, False, 0, True, False, ''),
            ('collector stopped before download', True, True, 0, False, False, 'missing'),
            ('collector left a partial result', True, True, 0, False, False, 'partial'),
            ('stop after archive upload', True, True, 0, False, False, 'partial'),
            ('standard box with a saved result and changed GPU groups', True, True, 0, False, True, ''),
            ('downloaded result with step times', True, True, 0, False, False, ''),
            ('saved offers with an old guest', True, False, 0, False, False, ''),
            ('missing guest checksum after cleanup', True, False, 0, False, False, ''),
            ('failed manifest upload after cleanup', True, False, 0, False, False, ''),
            ('interrupted payload upload after cleanup', True, False, 0, False, False, ''),
            ('legacy bundle after cleanup', True, False, 0, False, False, ''),
            ('legacy bundle with local inputs', True, False, 0, False, False, ''),
            ('tight replacement deadline', True, False, 0, False, False, ''),
        )
        for name, saved_offers, running_box, offer_reads, legacy_allowance, standard, archive in cases:
            with self.subTest(case=name):
                size = 'c7a.4xlarge' if standard or archive else 'g6.2xlarge'
                if standard or archive:
                    self.fake.quotas[region] = 16
                if archive:
                    self.fake.live_prices[region, size] = Decimal('.15')
                else:
                    self.fake.zone_prices[region, size] = {zone_a: Decimal('.2'), zone_b: Decimal('.3')}
                self.fake.objects.clear()
                self.fake.quota_timeouts.clear()
                self.fake.launch_errors = {} if running_box else {(region, size, zone_a): refusal}
                request_start = len(self.fake.launch_requests)
                booking_start = len(self.book.read_snapshot().gate_reservations)
                uploads = self.fake.events.count('put-object')
                saved_steps = {'launch': 1, 'import': 61, 'build start': 121, 'test start': 301, 'end': 541}
                result_download = self.worker.read_nextest_result
                interrupted_download = name == 'downloaded result with step times'
                cleaned_inputs = name.endswith('after cleanup') or name == 'tight replacement deadline'
                legacy_payload = name.startswith('legacy bundle')
                old_guest = name == 'saved offers with an old guest' or cleaned_inputs or legacy_payload
                failed_upload = name == 'failed manifest upload after cleanup'
                interrupted_upload = name == 'interrupted payload upload after cleanup'

                def add_step_times(key: str) -> None:
                    result = key.removesuffix('progress.json') + 'finished.json'
                    document = gpu_trial_records.mapping(cast(object, json.loads(self.fake.objects[result])))
                    document['steps'] = saved_steps
                    self.fake.objects[result] = json.dumps(document).encode()

                def stop_after_download(api: AwsCli, instance_id: str, bucket: trial.GpuTrialBucket, key: str, path: Path) -> bool:
                    if result_download(api, instance_id, bucket, key, path):
                        raise InterruptedError('The fixture stops after downloading the result')
                    return False

                archive_bytes, archive_minutes = 3_111_111_111, 12.75

                def publish_build(attempt: str) -> None:
                    prefix = f'artifacts/gpu-size-trial/{attempt}/'
                    self.fake.objects[prefix + 'archive-build.json'] = self.fake.archive_result(
                        attempt, archive_bytes, archive_minutes, 'The archive upload did not finish')
                    if archive == 'partial':
                        self.fake.objects[prefix + 'finished.json'] = self.fake.archive_result(
                            attempt, archive_bytes, archive_minutes, '')

                def restart(folder: Path, deployment: dict[str, object]) -> None:
                    manifest = gpu_trial_records.read_json(folder / 'manifest.json')
                    prefix = trial.GPU_TRIAL_REQUEST_PREFIX + ledger.text(manifest, 'trial') + '/'
                    legacy_source = b''
                    if legacy_payload:
                        with tarfile.open(folder / 'source.tar', 'w') as source_archive:
                            source_archive.add(folder / 'runtime.env', arcname='Cargo.toml')
                        legacy_source = (folder / 'source.tar').read_bytes()
                        hashes = gpu_trial_records.mapping(manifest['sha256'])
                        hashes['source.tar'] = hashlib.sha256(legacy_source).hexdigest()
                        trial.write_json(folder / 'manifest.json', manifest)
                        _ = (folder / 'cargo-home/dependency').write_text('legacy crate')
                    if interrupted_download:
                        with (mock.patch.object(self.fake, 'on_progress_download', new=add_step_times),
                              mock.patch.object(self.worker, 'read_nextest_result', new=stop_after_download),
                              self.assertRaisesRegex(InterruptedError, 'after downloading the result')):
                            self.worker.run_trial(folder, deployment, manifest)
                        booking, = self.book.read_snapshot().gate_reservations[booking_start:]
                        box = gpu_trial_records.gpu_box(folder, ledger.text(manifest, 'trial'), size, booking.attempt)
                        self.assertEqual(gpu_trial_records.read_json(box / 'finished.json')['steps'], saved_steps)
                        self.assertFalse((box / 'steps.json').exists())
                    elif archive:
                        partial = archive == 'partial'
                        self.fake.interrupted_result_targets.clear()
                        with (mock.patch.object(self.fake, 'lose_nextest_result', True),
                              mock.patch.object(self.fake, 'on_launch', new=publish_build),
                              mock.patch.object(self.fake, 'result_list_error', '' if partial else 'AccessDenied'),
                              mock.patch.object(self.fake, 'interrupt_result_download', partial),
                              self.assertRaisesRegex(AwsUnavailable, 'AccessDenied')):
                            self.worker.run_trial(folder, deployment, manifest)
                        if partial:
                            booking, = self.book.read_snapshot().gate_reservations[booking_start:]
                            box = gpu_trial_records.gpu_box(folder, ledger.text(manifest, 'trial'), size, booking.attempt)
                            target, = self.fake.interrupted_result_targets
                            result_path = box / 'finished.json'
                            self.assertEqual(target.parent, box)
                            self.assertNotEqual(target, result_path)
                            # Reproduce a partial result from a worker that writes directly to the final path.
                            _ = result_path.write_bytes(b'{"nextest":')
                    elif running_box:
                        with (mock.patch.object(self.fake, 'unconfirmed', True),
                              mock.patch.object(self.worker, 'finish_nextest',
                                  side_effect=InterruptedError('The fixture stops before saving the receipt')),
                              self.assertRaisesRegex(InterruptedError, 'before saving the receipt')):
                            self.worker.run_trial(folder, deployment, manifest)
                        booking, = self.book.read_snapshot().gate_reservations[booking_start:]
                        self.assertIsInstance(booking.state, ledger.GateRunning)
                        box = gpu_trial_records.gpu_box(folder, ledger.text(manifest, 'trial'), size, booking.attempt)
                        self.assertEqual(gpu_trial_records.read_json(box / 'finished.json')['status'], 'complete')
                        self.assertFalse((folder / 'online-result.json').exists())
                    else:
                        guest_program = (mock.patch.object(trial, 'guest_program', return_value='# Older Hana guest\n')
                                         if old_guest else nullcontext())
                        with (mock.patch.object(cloud_gate, 'save', new=interrupt_after_refusal), guest_program,
                              self.assertRaisesRegex(InterruptedError, 'after saving the refusal')):
                            self.worker.run_trial(folder, deployment, manifest)
                    first, = self.fake.launch_requests[request_start:]
                    self.assertEqual(first[:3], (region, size, zone_a))
                    if legacy_allowance:
                        path = folder / 'online.json'
                        online = gpu_trial_records.read_json(path)
                        online['box_extra_usd'] = '0.01'
                        trial.write_json(path, online)
                    if not saved_offers:
                        path = folder / 'online.json'
                        online = gpu_trial_records.read_json(path)
                        del online['ranked_offers']
                        online.update(quota_refused_regions=[refused_region], selected_attempt=first[3])
                        trial.write_json(path, online)
                        self.fake.quota_timeouts.add(refused_region)
                        if running_box:
                            self.fake.quota_timeouts.add(unavailable_region)
                    path = folder / 'online.json'
                    online = gpu_trial_records.read_json(path)
                    old_keys = [prefix + 'payload.tar', prefix + 'manifest.json']
                    if legacy_payload:
                        with BytesIO() as stream:
                            with tarfile.open(fileobj=stream, mode='w') as legacy_archive:
                                for member in ('source.tar', 'cargo-home', 'closure.json', 'runtime.env',
                                               'gpu-trial.nix', 'request.json', 'manifest.json'):
                                    legacy_archive.add(folder / member, arcname=member)
                            self.fake.objects[old_keys[0]] = stream.getvalue()
                        self.fake.objects[old_keys[1]] = (folder / 'manifest.json').read_bytes()
                        online['payload_sha256'] = hashlib.sha256(self.fake.objects[old_keys[0]]).hexdigest()
                        del online['request_keys'], online['manifest_sha256'], online['guest_sha256']
                        del online['cargo_home_sha256'], online['bundle_sizes'], online['shared_inputs_valid_through']
                        trial.write_json(path, online)
                    old_pair = {key: self.fake.objects[key] for key in old_keys}
                    if cleaned_inputs:
                        trial.remove_run_inputs(folder, self.fake.now, trial.validate_prepared(folder).identity)
                        if name == 'missing guest checksum after cleanup':
                            del online['guest_sha256'], online['request_keys'], online['manifest_sha256']
                            trial.write_json(path, online)
                    resumed = trial.GpuTrialWorker(self.worker.gates, self.worker.launch_times)
                    if failed_upload or interrupted_upload:
                        failed_put_start = len(self.fake.put_keys)
                        if interrupted_upload:
                            def interrupt_upload(key: str) -> None:
                                if key.endswith('/payload.tar'):
                                    staging, = folder.glob('upload-*/payload.tar')
                                    self.assertEqual(staging.read_bytes(), self.fake.objects[key])
                                    _ = staging.parent.rename(folder / 'upload-interrupted')
                                    raise RuntimeError('after staging the replacement')

                            with (mock.patch.object(self.fake, 'on_put', new=interrupt_upload),
                                  self.assertRaisesRegex(RuntimeError, 'after staging the replacement')):
                                resumed.execute(folder, deployment)
                            args = ['--cleanup', str(folder), '--directory', str(self.state), '--settings', str(self.settings)]
                            with mock.patch.object(cloud_gate, 'GateWorker', return_value=self.worker.gates):
                                self.assertEqual(trial.online_main(args), 0)
                            self.assertEqual(gpu_trial_records.read_json(gpu_trial_records.cleanup_receipt(folder)), {'trial': folder.name})
                        else:
                            with (mock.patch.object(self.fake, 'refuse_manifest_upload', True),
                                  self.assertRaisesRegex(AwsUnavailable, 'put-object: AccessDenied')):
                                resumed.execute(folder, deployment)
                        partial_key, = self.fake.put_keys[failed_put_start:]
                        self.assertNotIn(partial_key, old_keys)
                        self.assertEqual({key: self.fake.objects[key] for key in old_keys}, old_pair)
                        still_active = gpu_trial_records.read_json(path)
                        for field in ('request_keys', 'guest_sha256', 'payload_sha256', 'manifest_sha256'):
                            self.assertEqual(still_active[field], online[field])
                        self.assertEqual(self.fake.launch_requests[request_start:], [first])
                        expired = datetime.fromtimestamp(self.fake.now - 1, UTC)
                        for key in old_keys:
                            self.fake.expirations[key] = f'expiry-date="{format_datetime(expired, usegmt=True)}"'
                    if legacy_payload and cleaned_inputs:
                        self.fake.objects[old_keys[0]] = b'corrupted upload'
                        with self.assertRaisesRegex(ValueError, 'payload SHA-256 differs.*Prepare a new GPU trial'):
                            resumed.execute(folder, deployment)
                        self.assertEqual(self.fake.launch_requests[request_start:], [first])
                        self.fake.objects.update(old_pair)
                    if name == 'tight replacement deadline':
                        first_booking = self.book.read_snapshot().gate_reservations[booking_start]
                        stop_at = first_booking.expires - trial.HANA_EXPIRY_MARGIN_SECONDS
                        self.fake.now = stop_at - 45
                        shared_validity = online['shared_inputs_valid_through']
                        online['shared_inputs_valid_through'] = stop_at - 1
                        trial.write_json(path, online)
                        before_retry = len(self.fake.put_keys)
                        with self.assertRaisesRegex(ValueError, 'No Hana GPU Spot offer has capacity'):
                            resumed.execute(folder, deployment)
                        self.assertEqual(self.fake.put_keys[before_retry:], [])
                        self.assertEqual(self.fake.launch_requests[request_start:], [first])
                        online = gpu_trial_records.read_json(path)
                        online['shared_inputs_valid_through'] = shared_validity
                        trial.write_json(path, online)
                    if standard:
                        override_fixture_settings(conf.path('build_targets'), 'gpu_test_filter=group(=new-gpu-group)')
                    event_start = len(self.fake.events)
                    put_start = len(self.fake.put_keys)
                    if name == 'stop after archive upload':
                        (folder / 'stop-requested').touch()
                    resumed.execute(folder, deployment)
                    retry_events = self.fake.events[event_start:]
                    if old_guest:
                        active = gpu_trial_records.read_json(path)
                        new_keys = gpu_trial_records.mapping(active['request_keys'])
                        payload_key = ledger.text(new_keys, 'payload.tar')
                        manifest_key = ledger.text(new_keys, 'manifest.json')
                        self.assertEqual(self.fake.put_keys[put_start:], [payload_key, manifest_key])
                        self.assertNotIn(payload_key, old_keys)
                        self.assertNotIn(manifest_key, old_keys)
                        self.assertEqual({key: self.fake.objects[key] for key in old_keys}, old_pair)
                        first_launch = retry_events.index('run-instances:' + size)
                        self.assertEqual(retry_events[:first_launch].count('put-object'), 2)
                        payload = self.fake.objects[payload_key]
                        self.assertNotEqual(payload, old_pair[old_keys[0]])
                        packed_manifest = self.fake.objects[manifest_key]
                        with tarfile.open(fileobj=BytesIO(payload)) as bundle:
                            guest = bundle.extractfile('guest.py')
                            bundled = bundle.extractfile('manifest.json')
                            assert guest is not None and bundled is not None
                            guest_bytes = guest.read()
                            self.assertEqual(guest_bytes, trial.guest_program().encode())
                            self.assertEqual(bundled.read(), packed_manifest)
                            if legacy_payload:
                                source = bundle.extractfile('source.tar')
                                cargo = bundle.extractfile('cargo-home/dependency')
                                assert source is not None and cargo is not None
                                self.assertEqual(source.read(), legacy_source)
                                self.assertEqual(cargo.read(), b'legacy crate')
                        remote_manifest = gpu_trial_records.mapping(cast(object, json.loads(packed_manifest)))
                        self.assertEqual(gpu_trial_records.mapping(remote_manifest['sha256'])['guest.py'],
                                         hashlib.sha256(guest_bytes).hexdigest())
                        self.assertEqual(active['manifest_sha256'], hashlib.sha256(packed_manifest).hexdigest())
                        self.assertEqual(active['payload_sha256'], hashlib.sha256(payload).hexdigest())
                        user_data = ledger.text(self.fake.launches[-1], 'UserData')
                        download = next(line for line in user_data.splitlines() if line.startswith('download payload.tar '))
                        url = next(word for word in shlex.split(download) if word.startswith('https://'))
                        self.assertEqual(urlsplit(url).path, '/' + payload_key)
                        self.assertIn(str(active['payload_sha256']), shlex.split(download))
                        if legacy_payload:
                            self.assertNotIn('download source.tar', user_data)
                            self.assertEqual(retry_events.count('get-object:payload.tar'), int(cleaned_inputs))
                        if name == 'tight replacement deadline':
                            self.assertEqual(retry_events.count('head-object'), 2)
                        first_booking = self.book.read_snapshot().gate_reservations[booking_start]
                        self.assertEqual(active['stop_at'], first_booking.expires - trial.HANA_EXPIRY_MARGIN_SECONDS)
                    self.assertEqual(retry_events.count('describe-instance-type-offerings'), offer_reads)
                    self.assertEqual(retry_events.count('describe-spot-price-history'), offer_reads + int(not running_box))
                    self.assertNotIn('get-service-quota:' + refused_region, retry_events)
                    if running_box:
                        self.assertFalse(any(event.startswith('get-service-quota:') for event in retry_events))
                    if interrupted_download:
                        box = gpu_trial_records.gpu_box(folder, ledger.text(manifest, 'trial'), size, first[3])
                        self.assertEqual(gpu_trial_records.read_json(box / 'steps.json'), saved_steps)
                    if archive == 'missing':
                        self.assertEqual(retry_events.count('get-object:archive-build.json'), 1)
                    if archive == 'partial':
                        self.assertEqual(retry_events.count('get-object:finished.json'), 1)

                with mock.patch.object(self.worker, 'execute', new=restart):
                    if archive:
                        code, output, errors = self.archive_cli(size)
                    elif standard:
                        step = trial.NextestStep('none')
                        arguments = ('--workspace', '-E', f'not ({GPU_GROUP_FILTER})')
                        request = trial.HanaGpuRequest(arguments, (size,), step=step)
                        with (self.hana_run_fixture((size,), arguments, step=step),
                              redirect_stdout(StringIO()), redirect_stderr(StringIO()) as diagnostics):
                            nextest = trial.run_nextest(self.root, 'a' * 40, request)
                        self.assertEqual(nextest.stdout, NEXTEST_PASSED)
                        code, output, errors = nextest.exit_code, nextest.stdout, diagnostics.getvalue()
                    else:
                        code, output, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))

                self.assertEqual(code, 1 if archive == 'missing' else 0, errors)
                if archive:
                    self.assertTrue(output, errors)
                    result = gpu_trial_records.mapping(cast(object, json.loads(output)))
                    self.assertEqual((result['archive_bytes'], result['archive_minutes']),
                                     (archive_bytes, archive_minutes))
                    self.assertEqual(result['archive_upload_error'],
                        'The archive has no final upload result after the worker restarted' if archive == 'missing' else '')
                if interrupted_download:
                    self.assertIn('setup 2.0 min, compile 3.0 min, test 4.0 min', errors)
                requests = [request[:3] for request in self.fake.launch_requests[request_start:]]
                bookings = self.book.read_snapshot().gate_reservations[booking_start:]
                if running_box:
                    self.assertEqual(requests, [(region, size, zone_a)])
                    launched, = bookings
                else:
                    self.assertEqual(requests, [(region, size, zone_a), (region, size, zone_b)])
                    refused, launched = bookings
                    self.assertIsInstance(refused.state, ledger.GateAbsent)
                self.assertIsInstance(launched.state, ledger.GateTerminated)
                if failed_upload:
                    self.assertEqual(self.fake.events.count('put-object') - uploads, 9)
                elif interrupted_upload:
                    self.assertEqual(self.fake.events.count('put-object') - uploads, 8)
                elif old_guest:
                    self.assertEqual(self.fake.events.count('put-object') - uploads, 7)
                else:
                    self.assertEqual(self.fake.events.count('put-object') - uploads, 5)

    def test_hana_serializes_only_transfers_of_the_same_regional_input(self) -> None:
        home = trial.GpuTrialBucket('fixture-bucket', self.fake.region)
        remote = trial.GpuTrialBucket('fixture-remote-bucket', 'us-west-2')
        self.fake.regional_objects[remote.name] = {}

        def transfer(owner: str, bucket: trial.GpuTrialBucket, *entries: trial.SharedGpuInput) -> None:
            folder = fixtures / owner
            online: dict[str, object] = {'trial': owner, 'bucket': bucket.name, 'bucket_region': bucket.region,
                'result_bucket': home.name, 'result_bucket_region': home.region, 'upload_started': True}
            with ExitStack() as staging:
                uploads, _ = self.worker.prepare_shared_transfers(folder, online, entries, staging, last_stop_at=stop_at)
                self.worker.transfer_shared_inputs(folder, online, uploads, wait_lock=Lock(),
                                                   last_stop_at=stop_at, lifetime_s=5, stop_event=Event())

        stop_at = int(self.fake.now) + 3600
        since = datetime.fromtimestamp(self.fake.now, UTC)
        source = self.folder / 'source.tar'
        shared = trial.SharedGpuInput('source.tar', source, trial.digest(source))
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            fixtures = Path(directory)
            path = fixtures / 'source.tar'
            _ = path.write_bytes(b'other source')
            different = trial.SharedGpuInput('source.tar', path, trial.digest(path))
            cargo = fixtures / 'cargo-home.tar'
            _ = cargo.write_bytes(b'fixture Cargo home')
            dependency = trial.SharedGpuInput(cargo.name, cargo, trial.digest(cargo))
            source_started, allow_source, source_saved, allow_release = Event(), Event(), Event(), Event()
            same_wait, cargo_wait = Event(), Event()
            region_source = (home.region, home.name, shared.key)

            def start_upload(path: Path) -> None:
                if path == source and region_source not in self.fake.put_locations and not source_started.is_set():
                    source_started.set()
                    self.assertTrue(allow_source.wait(TEST_HANG_GUARD_SECS))

            def save_upload(key: str) -> None:
                if key == shared.key and self.fake.put_locations[-1] == region_source:
                    source_saved.set()
                    self.assertTrue(allow_release.wait(TEST_HANG_GUARD_SECS))

            self.fake.on_put_path = start_upload
            self.fake.on_put = save_upload
            log = TransferWaitLog({' waits for trial holder ': same_wait, ' waits for trial cargo-owner ': cargo_wait})
            with (self.subTest(case='release source before waiting for Cargo home'),
                  ThreadPoolExecutor(max_workers=3) as workers, redirect_stderr(log)):
                with self.book.gpu_input_uploads(home.region, dependency.key, trial='cargo-owner',
                                                 action='upload', clock=self.fake.clock):
                    holder = workers.submit(transfer, 'holder', home, shared, dependency)
                    try:
                        self.assertTrue(source_started.wait(TEST_HANG_GUARD_SECS))
                        for owner, bucket, entry in (('different key', home, different), ('different region', remote, shared)):
                            with self.subTest(independent=owner):
                                workers.submit(transfer, owner, bucket, entry).result(timeout=TEST_HANG_GUARD_SECS)
                                self.assertIn((bucket.region, bucket.name, entry.key), self.fake.put_locations)
                        self.fake.pause(2)
                        waiting = workers.submit(transfer, 'same input', home, shared)
                        self.assertTrue(same_wait.wait(TEST_HANG_GUARD_SECS), log.getvalue())
                        self.assertFalse(waiting.done())
                        allow_source.set()
                        self.assertTrue(source_saved.wait(TEST_HANG_GUARD_SECS))
                        workers.submit(transfer, 'reusable input', home, shared).result(timeout=TEST_HANG_GUARD_SECS)
                        self.assertFalse(waiting.done())
                        allow_release.set()
                        self.assertTrue(cargo_wait.wait(TEST_HANG_GUARD_SECS), log.getvalue())
                        waiting.result(timeout=TEST_HANG_GUARD_SECS)
                        self.assertFalse(holder.done())
                        self.fake.objects[dependency.key] = cargo.read_bytes()
                    finally:
                        allow_source.set()
                        allow_release.set()
                holder.result(timeout=TEST_HANG_GUARD_SECS)

            at = datetime.fromtimestamp(self.fake.now, UTC)
            label = f'{at:%Y-%m-%d %H:%M:%S UTC} GPU input {shared.key} in {home.region}'
            messages = log.getvalue().splitlines()
            self.assertIn(f'{label} waits for trial holder (upload since {since:%Y-%m-%d %H:%M:%S UTC})', messages)
            elapsed, = (line for line in messages if line.startswith(label) and ' waited ' in line)
            self.assertRegex(elapsed, rf'^{re.escape(label)} waited \d+\.\d{{2}} s$')
            self.assertCountEqual(self.fake.put_locations, [(home.region, home.name, different.key),
                (remote.region, remote.name, shared.key), region_source])

            self.fake.on_put_path = None
            self.fake.on_put = None
            del self.fake.objects[shared.key]
            controller_wait = Event()
            controller_label = f'GPU input {shared.key} in {home.region} controller'
            with (self.subTest(case='an older worker finishes the upload'), ThreadPoolExecutor(max_workers=1) as workers,
                  redirect_stderr(TransferWaitLog({controller_label + ' waits': controller_wait})) as controller_log):
                with control_lock(self.state / 'gpu-size-trial' / 'uploads'):
                    retry = workers.submit(transfer, 'retry after older worker', home, shared)
                    self.assertTrue(controller_wait.wait(TEST_HANG_GUARD_SECS), controller_log.getvalue())
                    self.fake.objects[shared.key] = source.read_bytes()
                retry.result(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(self.fake.put_locations.count(region_source), 1)
            self.assertIn('upload skipped', controller_log.getvalue())
            self.assertIn(f'{label} controller waits for an older worker', controller_log.getvalue())
            self.assertRegex(controller_log.getvalue(), rf'{re.escape(label)} controller waited \d+\.\d{{2}} s')

            lock_root = self.state / 'gpu-size-trial' / 'input-locks'
            with self.book.gpu_input_uploads(home.region, shared.key, trial='stale', action='upload', clock=self.fake.clock):
                record, = lock_root.glob('*.holder')
                saved = gpu_trial_records.read_json(record)
                pid = os.getpid()
                identity = process_start.process_start(pid)
                assert isinstance(identity, process_start.Started), identity
                self.assertEqual(saved, {'trial': 'stale', 'action': 'upload', 'region': home.region, 'key': shared.key,
                                         'since': int(self.fake.now), 'pid': pid, 'start': identity.start})
            with subprocess.Popen([sys.executable, '-c', 'pass']) as exited:
                self.assertEqual(exited.wait(timeout=TEST_HANG_GUARD_SECS), 0)
            wait_file = fixtures / 'retry after crash' / 'input-wait.json'
            for case, changes, expected_puts, holder_name in (
                ('ended process', {'pid': exited.pid}, 2, 'an unknown holder'),
                ('reused PID', {'start': identity.start + '-old'}, 3, 'an unknown holder'),
                ('live process', {}, 4, f'trial stale (upload since {at:%Y-%m-%d %H:%M:%S UTC})'),
            ):
                with self.subTest(holder_state=case):
                    trial.write_json(record, {**saved, **changes})
                    del self.fake.objects[shared.key]
                    stale_wait = Event()
                    with (ThreadPoolExecutor(max_workers=1) as workers,
                          redirect_stderr(TransferWaitLog({' waits for ': stale_wait})) as stale_log):
                        with exclusive(record.with_suffix('.lock'), wait=True) as locked:
                            self.assertIs(locked, LockResult.ACQUIRED)
                            retry = workers.submit(transfer, 'retry after crash', home, shared)
                            self.assertTrue(stale_wait.wait(TEST_HANG_GUARD_SECS), stale_log.getvalue())
                            self.assertEqual(gpu_trial_records.read_json(wait_file), {
                                'action': 'upload', 'region': home.region, 'key': shared.key,
                                'since': int(self.fake.now), 'pid': pid, 'start': identity.start,
                            })
                        retry.result(timeout=TEST_HANG_GUARD_SECS)
                    with self.assertRaises(FileNotFoundError):
                        _ = gpu_trial_records.read_json(wait_file)
                    self.assertIn(f'{label} waits for {holder_name}', stale_log.getvalue())
                    self.assertEqual(self.fake.put_locations.count(region_source), expected_puts)

    def test_hana_parallel_transfers_wait_for_their_own_inputs(self) -> None:
        region, bucket = 'eu-central-1', 'fixture-regional-bucket'
        closure = self.folder / 'closure.export'
        closure_key = trial.gpu_shared_input_key(closure.name, trial.digest(closure))
        source = self.folder / 'source.tar'
        source_key = trial.gpu_shared_input_key(source.name, trial.digest(source))
        self.fake.objects[closure_key] = closure.read_bytes()
        wait_file = self.folder / 'input-wait.json'

        for hold_source, fail_sync in ((False, False), (True, False), (False, True)):
            with self.subTest(hold_source=hold_source, fail_sync=fail_sync):
                self.fake.regional_objects[bucket] = {}
                online: dict[str, object] = {'trial': self.folder.name, 'bucket': bucket, 'bucket_region': region,
                    'region': region, 'result_bucket': 'fixture-bucket', 'result_bucket_region': self.fake.region,
                    'types': ['g6.2xlarge'], 'lifetime_minutes': 90, 'limit_usd': '6'}
                closure_wait, source_wait, copy_started, upload_started = Event(), Event(), Event(), Event()
                log = TransferWaitLog({' waits for trial closure-holder ': closure_wait,
                                       ' waits for trial source-holder ': source_wait})
                source_heads = 0

                sync_folder = atomic_file.sync_folder

                def sync_wait_record(folder: Path) -> None:
                    if fail_sync and folder == self.folder and not closure_wait.is_set():
                        self.assertEqual(gpu_trial_records.read_json(wait_file)['key'], closure_key)
                        closure_wait.set()
                        raise OSError('fixture wait record sync failed')
                    sync_folder(folder)

                def check_source(key: str) -> None:
                    nonlocal source_heads
                    if key == source_key:
                        source_heads += 1
                        if source_heads == 2:
                            self.assertTrue(closure_wait.wait(TEST_HANG_GUARD_SECS), log.getvalue())

                def copy_closure(destination: str, key: str) -> None:
                    self.assertEqual((destination, key), (bucket, closure_key))
                    copy_started.set()

                def upload_source(path: Path) -> None:
                    if path == source:
                        upload_started.set()

                with (ThreadPoolExecutor(max_workers=1) as worker, redirect_stderr(log),
                      mock.patch.object(atomic_file, 'sync_folder', new=sync_wait_record),
                      mock.patch.object(self.fake, 'on_missing_head', new=check_source),
                      mock.patch.object(self.fake, 'on_copy_start', new=copy_closure),
                      mock.patch.object(self.fake, 'on_put_path', new=upload_source),
                      ExitStack() as source_lock):
                    if hold_source:
                        _ = source_lock.enter_context(self.book.gpu_input_uploads(
                            region, source_key, trial='source-holder', action='upload', clock=self.fake.clock))
                    with self.book.gpu_input_uploads(region, closure_key, trial='closure-holder', action='copy',
                                                     clock=self.fake.clock):
                        batch = worker.submit(self.worker.artifacts, self.folder, online)
                        if fail_sync:
                            with self.assertRaisesRegex(atomic_file.AtomicDurabilityUnconfirmed, 'wait record sync failed'):
                                batch.result(timeout=TEST_HANG_GUARD_SECS)
                            with self.assertRaises(FileNotFoundError):
                                _ = gpu_trial_records.read_json(wait_file)
                            continue
                        if hold_source:
                            self.assertTrue(source_wait.wait(TEST_HANG_GUARD_SECS), log.getvalue())
                            self.assertEqual(gpu_trial_records.read_json(wait_file)['key'], source_key)
                        else:
                            self.assertTrue(upload_started.wait(TEST_HANG_GUARD_SECS), log.getvalue())
                            self.assertEqual(gpu_trial_records.read_json(wait_file)['key'], closure_key)
                    if hold_source:
                        self.assertTrue(copy_started.wait(TEST_HANG_GUARD_SECS), log.getvalue())
                        self.assertEqual(gpu_trial_records.read_json(wait_file)['key'], source_key)
                    source_lock.close()
                    batch.result(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(self.fake.regional_objects[bucket][source_key], source.read_bytes())
                self.assertEqual(self.fake.regional_objects[bucket][closure_key], closure.read_bytes())
                with self.assertRaises(FileNotFoundError):
                    _ = gpu_trial_records.read_json(wait_file)

    def test_hana_parallel_transfers_join_before_staging_cleanup(self) -> None:
        region, bucket = 'eu-central-1', 'fixture-regional-bucket'
        closure = self.folder / 'closure.export'
        closure_key = trial.gpu_shared_input_key(closure.name, trial.digest(closure))
        source = self.folder / 'source.tar'
        source_key = trial.gpu_shared_input_key(source.name, trial.digest(source))
        self.fake.objects[closure_key] = closure.read_bytes()

        for case in ('both fail', 'interrupt during copy', 'interrupt during input wait', 'interrupt before join'):
            with self.subTest(case=case), ExitStack() as held:
                self.fake.regional_objects[bucket] = {source_key: source.read_bytes()}
                online: dict[str, object] = {'trial': self.folder.name, 'bucket': bucket, 'bucket_region': region,
                    'region': region, 'result_bucket': 'fixture-bucket', 'result_bucket_region': self.fake.region,
                    'types': ['g6.2xlarge'], 'lifetime_minutes': 90, 'limit_usd': '6'}
                copy_ready, upload_ready, release, upload_ended = Event(), Event(), Event(), Event()
                diagnostics = TransferWaitLog({' waits for trial closure-holder ': copy_ready})
                if case in ('interrupt during input wait', 'interrupt before join'):
                    _ = held.enter_context(self.book.gpu_input_uploads(
                        region, closure_key, trial='closure-holder', action='copy', clock=self.fake.clock))

                def copy_closure(destination: str, key: str) -> None:
                    self.assertEqual((destination, key), (bucket, closure_key))
                    copy_ready.set()
                    self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
                    if case == 'both fail':
                        raise AwsUnavailable('fixture copy failed')

                def upload_cargo(path: Path) -> None:
                    self.assertEqual(path.name, 'cargo-home.tar')
                    upload_ready.set()
                    self.assertTrue(copy_ready.wait(TEST_HANG_GUARD_SECS), diagnostics.getvalue())
                    if case == 'both fail':
                        raise AwsUnavailable('fixture upload failed')
                    self.assertTrue(release.wait(TEST_HANG_GUARD_SECS))
                    with tarfile.open(path) as archive:
                        self.assertIn('cargo-home', archive.getnames())
                    upload_ended.set()

                interrupted_join = False
                first_interrupt = False
                set_event = Event.set

                def fixture_interrupt(*signal_arguments: object) -> None:
                    nonlocal first_interrupt
                    self.assertEqual(signal_arguments[0], signal.SIGINT)
                    if first_interrupt:
                        raise KeyboardInterrupt('second interrupt before join')
                    first_interrupt = True
                    raise KeyboardInterrupt('first interrupt')

                if case == 'interrupt before join':
                    previous = signal.signal(signal.SIGINT, fixture_interrupt)
                    _ = held.callback(signal.signal, signal.SIGINT, previous)

                def interrupt_before_join(event: Event) -> None:
                    nonlocal interrupted_join
                    if (case == 'interrupt before join' and first_interrupt and not interrupted_join
                            and current_thread() is main_thread()):
                        interrupted_join = True
                        self.assertFalse(upload_ended.is_set())
                        signal.raise_signal(signal.SIGINT)
                    set_event(event)

                def wait_for_workers(futures: tuple[Future[None], ...], *, timeout: float | None = None,
                                     return_when: str = ALL_COMPLETED) -> None:
                    nonlocal interrupted_join
                    if timeout is None and return_when == ALL_COMPLETED:
                        if case != 'both fail' and not interrupted_join:
                            interrupted_join = True
                            self.assertFalse(upload_ended.is_set())
                            raise KeyboardInterrupt('second interrupt')
                        release.set()
                        _, pending = wait(futures, timeout=TEST_HANG_GUARD_SECS)
                        self.assertFalse(pending)
                        return
                    self.assertTrue(copy_ready.wait(TEST_HANG_GUARD_SECS), diagnostics.getvalue())
                    self.assertTrue(upload_ready.wait(TEST_HANG_GUARD_SECS))
                    if case == 'both fail':
                        done, _ = wait(futures, timeout=TEST_HANG_GUARD_SECS, return_when=return_when)
                        release.set()
                        self.assertTrue(done)
                        return
                    if case == 'interrupt before join':
                        signal.raise_signal(signal.SIGINT)
                        return
                    raise KeyboardInterrupt('first interrupt')

                expected = (self.assertRaisesRegex(AwsUnavailable, '^fixture upload failed$') if case == 'both fail'
                            else self.assertRaisesRegex(KeyboardInterrupt, '^first interrupt$'))
                started = len(self.fake.events)
                charges = len(self.book.read_snapshot().gpu_closure_copies)
                with (mock.patch.object(self.fake, 'on_copy_start', new=copy_closure),
                      mock.patch.object(self.fake, 'on_put_path', new=upload_cargo),
                      mock.patch.object(Event, 'set', new=interrupt_before_join),
                      mock.patch.object(trial, 'wait', new=wait_for_workers),
                      redirect_stderr(diagnostics), expected):
                    self.worker.artifacts(self.folder, online)
                operations = self.fake.events[started:]
                if case == 'both fail':
                    self.assertIn('GPU input copy also failed: fixture copy failed\n', diagnostics.getvalue())
                else:
                    self.assertTrue(interrupted_join)
                    self.assertTrue(upload_ended.is_set())
                    self.assertNotIn('also failed', diagnostics.getvalue())
                if case == 'interrupt before join':
                    self.assertIs(signal.getsignal(signal.SIGINT), fixture_interrupt)
                if case == 'interrupt during copy':
                    self.assertIn('abort-multipart-upload', operations)
                self.assertNotIn('upload-part-copy', operations)
                self.assertNotIn('complete-multipart-upload', operations)
                self.assertEqual(self.book.read_snapshot().gpu_closure_copies[charges:], [])
                with self.assertRaises(FileNotFoundError):
                    _ = gpu_trial_records.read_json(self.folder / 'input-wait.json')

    def test_hana_reuses_shared_inputs_and_signs_their_hash_keys(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        closure = self.folder / 'closure.export'
        sha256 = trial.digest(closure)
        closure_key = trial.GPU_TRIAL_REQUEST_PREFIX + 'closure/' + sha256 + '.export'
        source = self.folder / 'source.tar'
        source_key = trial.GPU_TRIAL_REQUEST_PREFIX + 'source/' + trial.digest(source) + '.tar'
        dependency = self.folder / 'cargo-home/dependency'
        cases = (
            ('closure absent', None, True, 'crate', True, 0),
            ('closure present, far expiry', timedelta(days=5), False, 'crate', False, 0),
            ('closure present, expiry inside the trial lifetime', timedelta(minutes=30), True, 'crate', False, 0),
            ('changed Cargo archive', timedelta(days=5), False, 'different crate', True, 0),
            ('reused inputs near the stop time', timedelta(days=5), False, 'different crate', False, 12),
            ('one shared upload near the stop time', timedelta(minutes=30), True, 'different crate', False, 10),
        )
        cargo_keys: dict[str, str] = {}
        for name, time_until_expiry, upload_closure, contents, upload_cargo, put_seconds in cases:
            with self.subTest(case=name):
                _ = dependency.write_text(contents)
                expiry = None
                if time_until_expiry is not None:
                    expiry = datetime.fromtimestamp(self.fake.now, UTC) + time_until_expiry
                    self.fake.objects[closure_key] = closure.read_bytes()
                    expiry_date = format_datetime(expiry, usegmt=True)
                    self.fake.expirations[closure_key] = f'expiry-date="{expiry_date}", rule-id="GateArtifacts"'
                put_start = len(self.fake.put_keys)
                launch_start = len(self.fake.launches)

                with ExitStack() as timing:
                    if put_seconds:
                        deadline = self.fake.now + trial.hana_nextest_limits(
                            trial.HanaGpuRequest(('--test', 'shader_variants'), (size,))).lifetime_minutes * 60
                        self.fake.live_prices[self.fake.region, size] = Decimal('1')
                        self.fake.put_seconds = put_seconds

                        def lower_price(_seconds: float) -> None:
                            self.fake.live_prices[self.fake.region, size] = Decimal('.44')
                            self.fake.now = deadline - 70

                        _ = timing.enter_context(mock.patch.object(self.worker.gates, 'pause', new=lower_price))
                    code, output, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))

                self.assertEqual(code, 0, errors)
                prefix = trial.GPU_TRIAL_REQUEST_PREFIX + ledger.text(self.fake.manifest, 'trial') + '/'
                manifest = gpu_trial_records.mapping(cast(object, json.loads(self.fake.objects[prefix + 'manifest.json'])))
                cargo_sha256 = ledger.text(gpu_trial_records.mapping(manifest['sha256']), 'cargo-home.tar')
                cargo_key = trial.GPU_TRIAL_REQUEST_PREFIX + 'cargo-home/' + cargo_sha256 + '.tar'
                self.assertEqual(cargo_sha256, hashlib.sha256(self.fake.objects[cargo_key]).hexdigest())
                with tarfile.open(fileobj=BytesIO(self.fake.objects[cargo_key])) as archive:
                    crate = archive.extractfile('cargo-home/dependency')
                    assert crate is not None
                    self.assertEqual(crate.read(), contents.encode())
                with tarfile.open(fileobj=BytesIO(self.fake.objects[prefix + 'payload.tar'])) as payload:
                    self.assertCountEqual(payload.getnames(), ('runtime.env', 'gpu-trial.nix', 'closure.json',
                                                                'request.json', 'guest.py', 'manifest.json'))
                    bundled_manifest = payload.extractfile('manifest.json')
                    assert bundled_manifest is not None
                    self.assertEqual(bundled_manifest.read(), self.fake.objects[prefix + 'manifest.json'])
                expected = [prefix + 'payload.tar', prefix + 'manifest.json']
                if time_until_expiry is None:
                    expected.append(source_key)
                    self.assertEqual(self.fake.objects[source_key], source.read_bytes())
                if upload_cargo:
                    self.assertNotIn(cargo_key, cargo_keys.values())
                    cargo_keys[contents] = cargo_key
                    expected.append(cargo_key)
                else:
                    self.assertEqual(cargo_key, cargo_keys[contents])
                if upload_closure:
                    expected.append(closure_key)
                    self.assertEqual(self.fake.objects[closure_key], closure.read_bytes())
                else:
                    assert expiry is not None
                    skip_line = next((line for line in (output + errors).splitlines() if 'upload skipped' in line), '')
                    self.assertIn('upload skipped', skip_line)
                    self.assertIn(expiry.strftime('%Y-%m-%d %H:%M UTC'), skip_line)
                    self.assertRegex(skip_line, r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC GPU trial')
                self.assertCountEqual(self.fake.put_keys[put_start:], expected)
                launch, = self.fake.launches[launch_start:]
                user_data = ledger.text(launch, 'UserData')
                self.assertTrue(user_data.startswith('#!/bin/sh\n'), f'UserData starts with {user_data[:4]!r}')
                for artifact, key in (('closure.export', closure_key), ('source.tar', source_key),
                                      ('cargo-home.tar', cargo_key)):
                    download = next(line for line in user_data.splitlines() if line.startswith(f'download {artifact} '))
                    url = next(word for word in shlex.split(download) if word.startswith('https://'))
                    self.assertEqual(urlsplit(url).path, '/' + key)

        claim = self.prepare_assigned_trial()
        cargo_key = cargo_keys['different crate']
        for case, shared_uploads, publish_after, put_seconds, seconds_left in (
            ('another worker publishes all shared inputs', (), (cargo_key, 1), 2, 35),
            ('another worker publishes source and Cargo home', (closure_key,), (closure_key, 2), 1, 36),
        ):
            with self.subTest(case=case):
                shared = {key: self.fake.objects.pop(key) for key in (closure_key, source_key, cargo_key)}
                for key in shared:
                    _ = self.fake.expirations.pop(key, None)
                stop_at = int(self.fake.now) + 600
                online: dict[str, object] = {'trial': claim, 'bucket': 'fixture-bucket', 'bucket_region': self.fake.region,
                    'region': self.fake.region, 'types': [size], 'lifetime_minutes': 90, 'stop_at': stop_at}
                missing_checks = 0

                def publish_shared_inputs(key: str) -> None:
                    nonlocal missing_checks
                    if key != publish_after[0]:
                        return
                    missing_checks += 1
                    if missing_checks != publish_after[1]:
                        return
                    for input_key, contents in shared.items():
                        if input_key not in shared_uploads:
                            with self.book.gpu_input_uploads(self.fake.region, input_key, trial='another-worker',
                                                             action='upload', clock=self.fake.clock):
                                self.fake.objects[input_key] = contents
                    # Leave 35 seconds for API calls and four seconds for the uploads.
                    self.fake.now = stop_at - 39

                self.fake.on_missing_head = publish_shared_inputs
                self.fake.put_seconds = put_seconds
                put_start = len(self.fake.put_keys)
                self.worker.artifacts(self.folder, online)
                self.assertEqual(self.fake.clock(), stop_at - seconds_left)
                prefix = trial.GPU_TRIAL_REQUEST_PREFIX + claim + '/'
                self.assertEqual(self.fake.put_keys[put_start:],
                                 [*shared_uploads, prefix + 'payload.tar', prefix + 'manifest.json'])
                self.assertIs(gpu_trial_records.read_json(self.folder / 'online.json')['uploaded'], True)

    def test_saved_legacy_upload_keeps_its_trial_payload_link(self) -> None:
        prefix = trial.GPU_TRIAL_REQUEST_PREFIX + self.folder.name + '/'
        with BytesIO() as stream:
            with tarfile.open(fileobj=stream, mode='w') as payload:
                for name in ('source.tar', 'cargo-home', 'closure.json', 'manifest.json'):
                    payload.add(self.folder / name, arcname=name)
                trial.add_payload_member(payload, 'guest.py', trial.guest_program().encode())
            saved = stream.getvalue()
        self.fake.objects[prefix + 'payload.tar'] = saved
        online: dict[str, object] = {'uploaded': True, 'trial': self.folder.name, 'bucket': 'fixture-bucket',
                                     'payload_sha256': hashlib.sha256(saved).hexdigest(), 'lifetime_minutes': 60}
        request: dict[str, object] = {'attempt': 'fixture-attempt', 'instance_type': self.fake.types[0],
                                     'started': int(self.fake.now), 'expires': int(self.fake.now) + 3600}
        for shared_closure in (False, True):
            with self.subTest(shared_closure=shared_closure):
                online['closure_by_sha256'] = shared_closure
                self.worker.artifacts(self.folder, online)
                links = self.worker.signed_links(self.folder, online, request)
                self.assertEqual(urlsplit(links['payload']).path, '/' + prefix + 'payload.tar')
                self.assertEqual(set(links) & {'source', 'cargo_home'}, set())
                expected_closure = (trial.GPU_TRIAL_REQUEST_PREFIX + 'closure/'
                                    + trial.digest(self.folder / 'closure.export') + '.export'
                                    if shared_closure else prefix + 'closure.export')
                self.assertEqual(urlsplit(links['closure']).path, '/' + expected_closure)
        self.assertEqual(self.fake.put_keys, [])

    def test_gpu_user_data_with_a_long_signing_token_fits_both_request_kinds(self) -> None:
        self.fake.session_token = base64.b64encode(Random(0).randbytes(990)).decode()
        online: dict[str, object] = {'trial': 'a' * 32, 'bucket': 'fixture-gate-artifacts-' + 'b' * 30,
                                     'bucket_region': self.worker.gates.api.region,
                                     'closure_by_sha256': True, 'cargo_home_sha256': 'c' * 64,
                                     'payload_sha256': 'd' * 64, 'public_paths_sha256': 'f' * 64}
        start = int(self.fake.now)
        request: dict[str, object] = {'attempt': 'e' * 64, 'instance_type': 'g6.2xlarge', 'started': start,
                                     'expires': start + 3600}
        system = '/nix/store/' + 'a' * 32 + '-nixos-system-gpu-trial-26.11'
        toolchain = '/nix/store/' + 'b' * 32 + '-rust-default-1.95.0'
        manifest_path = self.folder / 'manifest.json'
        comparison = gpu_trial_records.read_json(manifest_path)
        hana = {**comparison, 'hana_nextest': {'arguments': ['--test', 'fixture'], 'instance_types': ['g6.2xlarge']}}
        replacement = trial.GPU_TRIAL_REQUEST_PREFIX + 'a' * 32 + '/payloads/' + 'd' * 64
        resumed = dict(online, request_keys={'payload.tar': replacement + '/payload.tar',
                                            'manifest.json': replacement + '/manifest.json'})
        # Measure these limits with the bootstrap at 814dc23e3b.
        for manifest, saved, old_size in ((hana, online, 16655), (hana, resumed, 16655), (comparison, online, 22286)):
            with self.subTest(hana='hana_nextest' in manifest, replacement='request_keys' in saved):
                trial.write_json(manifest_path, manifest)
                links = self.worker.signed_links(self.folder, saved, request)
                script = trial.gpu_user_data(links, system, toolchain, start + 3600, start + 3300)
                self.assertLessEqual(len(script.encode()), min(old_size, 16384))

    def test_hana_daily_limit_before_upload_and_at_booking(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}

        def fill_limit(_key: str) -> None:
            self.fake.on_put = None
            self.costs({'daily_limit_usd': '0.01'})

        for case in ('full before upload', 'full during upload', 'outside daily limit'):
            with self.subTest(case=case):
                during = case == 'full during upload'
                outside = case == 'outside daily limit'
                scope = OutsideDailyLimit('nate allows this Hana GPU run') if outside else COUNTED_IN_DAILY_LIMIT
                self.costs({'daily_limit_usd': '20' if during else '0.01'})
                start = len(self.fake.events)
                self.fake.on_put = fill_limit if during else None
                with mock.patch.object(self.worker, 'prepare_input_bucket', wraps=self.worker.prepare_input_bucket) as bucket:
                    code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'), daily_limit=scope)
                events = [event.partition(':')[0] for event in self.fake.events[start:]]
                folder = aws_config.gpu_trial_root() / str(self.fake.manifest['trial'])
                bookings = self.book.read_snapshot().gate_reservations
                if outside:
                    self.assertEqual(code, 0, errors)
                    self.assertIn('put-object', events)
                    self.assertIn('run-instances', events)
                    booking, = bookings
                    self.assertEqual(booking.daily_limit, scope)
                    continue
                self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT, errors)
                self.assertIn('Hana GPU infrastructure failure: daily_limit', errors)
                self.assertEqual(bookings, [])
                self.assertNotIn('run-instances', events)
                self.assertTrue((folder / 'inputs-removed.json').is_file())
                self.assertFalse(any((folder / name).exists() for name in trial.RUN_INPUT_NAMES))
                if during:
                    self.assertIn('put-object', events)
                else:
                    bucket.assert_not_called()
                    self.assertNotIn('bucket', gpu_trial_records.read_json(folder / 'online.json'))
                    self.assertEqual(self.fake.put_keys, [])
                    self.assertFalse(any('bucket' in event or 'upload' in event or 'copy' in event
                                         or event in ('put-object', 'cp') for event in events), events)

    def test_hana_region_pin_and_daily_limit_words_reach_the_booking(self) -> None:
        size = 'g6.2xlarge'
        first, second, _third = conf.read('cloud_gate').words('spot_candidate_regions')
        self.fake.quotas = {first: 8, second: 8}
        self.fake.live_prices = {(first, size): Decimal('.2'), (second, size): Decimal('.4')}
        words = OutsideDailyLimit('nate allows this Hana GPU run')
        request = trial.HanaGpuRequest(('--test', 'shader_variants'), (size,), Pinned(second), words)
        self.assertEqual(trial.nextest_request({'hana_nextest': request.fields()}), request)

        code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'), Pinned(second), words)

        self.assertEqual(code, 0, errors)
        booking, = self.book.read_snapshot().gate_reservations
        self.assertEqual((booking.region, booking.daily_limit), (second, words))

    def test_hana_books_the_uploaded_bundle_only_outside_the_home_region(self) -> None:
        size = 'g6.2xlarge'
        cpu = 'c7a.4xlarge'
        home = conf.read(self.settings).text('region')
        remote = 'eu-central-1'
        cpu_region = 'us-west-2'
        long_region = 'us-gov-west-1'
        values = conf.path('cloud_gate')
        override_fixture_settings(values, f'spot_candidate_regions={home} {remote} {cpu_region} {long_region}\n'
            + '# range: 0..\ngpu_size_trial.transfer_usd_per_gb=0.02')
        regions = ledger.rows(self.deployment, 'regions')
        self.deployment['regions'] = [regions[0], *(dict(regions[1], region=region,
            subnets=[{'id': 'subnet-fixture', 'zone': region + 'a'}]) for region in (remote, cpu_region, long_region))]
        self.fake.quotas = dict.fromkeys((home, remote, long_region), 8)
        self.fake.live_prices = {(region, size): Decimal('.44') for region in self.fake.quotas}
        self.fake.quotas[cpu_region] = 16
        self.fake.live_prices[cpu_region, cpu] = Decimal('.20')
        self.deployment['deployment_id'] = 'd' * 32
        trial.write_json(self.root / 'targets/aws/gate-deployment.json', self.deployment)
        closure = self.folder / 'closure.export'
        with closure.open('wb') as stream:
            _ = stream.truncate(11 * 1024**2)
        ledger.mapping(self.fake.manifest['sha256'])['closure.export'] = trial.digest(closure)
        _ = self.enterContext(mock.patch.object(trial, 'GPU_CLOSURE_COPY_PART_BYTES', 5 * 1024**2))
        name = f"cloud-claude-gate-{'d' * 32}-{remote}"

        def require_copy_reservation(bucket: str, key: str) -> None:
            trial_id = ledger.text(self.fake.manifest, 'trial')
            saved, = (row for row in self.book.read_snapshot().gpu_closure_copies if row.trial.trial_id == trial_id)
            self.assertEqual((saved.bucket, saved.key), (bucket, key))
            self.assertIsInstance(saved.state, ledger.GpuClosureCopyPending)
            self.assertEqual(saved.transfer.usd, Decimal(closure.stat().st_size) * Decimal('.02') / 10**9)

        self.fake.on_copy_start = require_copy_reservation
        overlap = Barrier(2, timeout=TEST_HANG_GUARD_SECS)

        def copy_with_source(bucket: str, key: str) -> None:
            require_copy_reservation(bucket, key)
            _ = overlap.wait()

        def check_upload_order(path: Path) -> None:
            if path.name == 'source.tar':
                _ = overlap.wait()
            if path.name in ('payload.tar', 'manifest.json'):
                trial_id = ledger.text(self.fake.manifest, 'trial')
                copied, = (row for row in self.book.read_snapshot().gpu_closure_copies if row.trial.trial_id == trial_id)
                self.assertIsInstance(copied.state, ledger.GpuClosureCopyCompleted)
                uploads = self.fake.regional_objects[name]
                self.assertIn(trial.gpu_shared_input_key('source.tar', trial.digest(self.folder / 'source.tar')), uploads)
                self.assertTrue(any(key.endswith('.tar') and '/cargo-home/' in key for key in uploads))

        def check_transfer_log(errors: str, entry: str, checksum: str, action: str, region: str, size_gb: str) -> None:
            stamp = r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC'
            label = re.escape(f'GPU trial {entry} {checksum[:12]} {action} to {region}')
            self.assertRegex(errors, rf'(?m)^{stamp} {label} started, {re.escape(size_gb)} GB$')
            self.assertRegex(errors, rf'(?m)^{stamp} {label} done in \d+\.\d{{2}} s$')
        for case, region, grant, copied in (('old grant', remote, False, False), ('home', home, False, False),
                                             ('long name', long_region, False, False),
                                             ('first regional run', remote, True, True),
                                             ('next regional run', remote, True, False),
                                             ('concurrent create', remote, True, False),
                                             ('refresh budget refusal', remote, True, False),
                                             ('copy budget refusal', remote, True, False),
                                             ('EC2 refusal after copy', remote, True, True),
                                             ('CPU old grant', cpu_region, False, False),
                                             ('CPU first regional run', cpu_region, True, True),
                                             ('CPU next regional run', cpu_region, True, False)):
            with self.subTest(case=case):
                self.fake.allow_regional_buckets = grant
                self.fake.concurrent_bucket_create = case == 'concurrent create'
                started = len(self.fake.events)
                puts = len(self.fake.put_locations)
                launches = len(self.fake.launches)
                booking_start = len(self.book.read_snapshot().gate_reservations)
                charge_start = len(self.book.read_snapshot().gpu_closure_copies)
                if case == 'refresh budget refusal':
                    request = trial.HanaGpuRequest(('--test', 'shader_variants'), (size,), Pinned(region))
                    folder = self.folder.with_name('regional-refresh')
                    folder.mkdir()
                    with self.hana_run_fixture(request.instance_types, request.arguments, region=request.region):
                        trial.prepare_locked(self.root, 'a' * 40, folder, request)
                    manifest = gpu_trial_records.read_json(folder / 'manifest.json')
                    artifacts = self.worker.artifacts

                    def interrupt_after_upload(folder: Path, online: dict[str, object]) -> None:
                        artifacts(folder, online)
                        raise InterruptedError('before input refresh')

                    with (mock.patch.object(self.worker, 'artifacts', new=interrupt_after_upload),
                          self.assertRaisesRegex(InterruptedError, 'before input refresh')):
                        self.worker.run_trial(folder, self.deployment, manifest)
                    path = folder / 'online.json'
                    online = gpu_trial_records.read_json(path)
                    self.assertIs(online['uploaded'], True)
                    online['shared_inputs_valid_through'] = int(self.fake.now) - 1
                    trial.write_json(path, online)
                    closure_key = trial.gpu_shared_input_key(closure.name, trial.digest(closure))
                    regional_objects = self.fake.regional_objects[name]
                    saved_closure = regional_objects.pop(closure_key)
                    before_refresh = len(self.fake.events)
                    before_puts = self.fake.put_keys.copy()
                    override_fixture_settings(values, 'gpu_size_trial.transfer_usd_per_gb=1000')
                    try:
                        with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as diagnostic:
                            self.worker.run_trial(folder, self.deployment, manifest)
                    finally:
                        override_fixture_settings(values, 'gpu_size_trial.transfer_usd_per_gb=0.02')
                        regional_objects[closure_key] = saved_closure
                    self.assertEqual(self.fake.put_keys, before_puts)
                    self.assertNotIn('create-multipart-upload', self.fake.events[before_refresh:])
                    saved = self.book.read_snapshot()
                    self.assertEqual(saved.gpu_closure_copies[charge_start:], [])
                    self.assertEqual(saved.gate_reservations[booking_start:], [])
                    receipt = gpu_trial_records.read_json(folder / 'online-result.json')
                    self.assertEqual(receipt['status'], 'budget stop')
                    self.assertEqual(receipt['reason'], 'gpu_size_trial_limit_usd')
                    capacity = gpu_trial_records.read_json(folder / 'capacity-round-1.json')
                    self.assertEqual(capacity['outcome'], receipt['status'])
                    stamp = datetime.fromtimestamp(ledger.instant(capacity, 'ended_at'), UTC)
                    line = f'{stamp:%Y-%m-%d %H:%M:%S UTC} GPU capacity round 1 ended with status budget stop.'
                    self.assertIn(line + ' Offers tried none.', diagnostic.getvalue())
                    continue
                if case == 'copy budget refusal':
                    with closure.open('ab') as stream:
                        _ = stream.write(b'new closure')
                    ledger.mapping(self.fake.manifest['sha256'])['closure.export'] = trial.digest(closure)
                    override_fixture_settings(values, 'gpu_size_trial.transfer_usd_per_gb=1000')
                elif case == 'EC2 refusal after copy':
                    override_fixture_settings(values, 'gpu_size_trial.transfer_usd_per_gb=0.02')
                    first, second = remote + 'a', remote + 'b'
                    remote_deployment = next(row for row in ledger.rows(self.deployment, 'regions') if row['region'] == remote)
                    remote_deployment['subnets'] = [*ledger.rows(remote_deployment, 'subnets'),
                                                    {'id': 'subnet-retry', 'zone': second}]
                    self.fake.subnet_zones['subnet-retry'] = second
                    self.fake.zone_prices[remote, size] = {first: Decimal('.32'), second: Decimal('.44')}
                    self.fake.launch_errors[remote, size, first] = (
                        'An error occurred (InsufficientInstanceCapacity) when calling the RunInstances operation: fixture')
                    trial.write_json(self.root / 'targets/aws/gate-deployment.json', self.deployment)
                cpu_run = region == cpu_region
                if cpu_run:
                    request = trial.HanaGpuRequest(('--workspace',), (cpu,), Pinned(region),
                                                   step=trial.CargoStep('check'))
                    with (self.hana_run_fixture(request.instance_types, request.arguments,
                                                region=request.region, step=request.step),
                          redirect_stderr(StringIO()) as diagnostic):
                        code = trial.run_nextest(self.root, 'a' * 40, request).exit_code
                    errors = diagnostic.getvalue()
                elif case == 'first regional run':
                    with (mock.patch.object(self.fake, 'on_copy_start', new=copy_with_source),
                          mock.patch.object(self.fake, 'on_put_path', new=check_upload_order)):
                        code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'), Pinned(region))
                    source = self.folder / 'source.tar'
                    check_transfer_log(errors, 'closure', trial.digest(closure), 'copy', region, '0.01')
                    check_transfer_log(errors, 'source', trial.digest(source), 'upload', region, '0.00')
                    self.assertNotRegex(errors, r'GPU trial (payload|manifest) .*upload to')
                else:
                    code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'), Pinned(region))
                saved = self.book.read_snapshot()
                if case == 'copy budget refusal':
                    self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT, errors)
                    self.assertIn('gpu_size_trial_limit_usd', errors)
                    self.assertNotIn('create-multipart-upload', self.fake.events[started:])
                    self.assertEqual(saved.gpu_closure_copies[charge_start:], [])
                    self.assertEqual(saved.gate_reservations[booking_start:], [])
                    folder = aws_config.gpu_trial_root() / ledger.text(self.fake.manifest, 'trial')
                    receipt = gpu_trial_records.read_json(folder / 'capacity-round-1.json')
                    stamp = datetime.fromtimestamp(ledger.instant(receipt, 'ended_at'), UTC)
                    self.assertEqual(receipt['outcome'], 'budget stop')
                    line = f'{stamp:%Y-%m-%d %H:%M:%S UTC} GPU capacity round 1 ended with status budget stop.'
                    self.assertIn(line + ' Offers tried none.', errors)
                    continue
                if case == 'EC2 refusal after copy':
                    self.assertEqual(code, 0, errors)
                    refused, launched = saved.gate_reservations[booking_start:]
                    self.assertIsInstance(refused.state, ledger.GateAbsent)
                    self.assertIsInstance(launched.state, ledger.GateTerminated)
                    charge, = saved.gpu_closure_copies[charge_start:]
                    self.assertIsInstance(charge.state, ledger.GpuClosureCopyCompleted)
                    self.assertEqual(charge.trial, refused.trial)
                    self.assertEqual(charge.trial, launched.trial)
                    self.assertEqual(self.fake.events[started:].count('complete-multipart-upload'), 1)
                    self.fake.launch_errors.clear()
                    continue
                self.assertEqual(code, 0, errors)
                trial_id = ledger.text(self.fake.manifest, 'trial')
                booking = saved.gate_reservations[-1]
                self.assertEqual(booking.region, region)
                input_bucket = f"cloud-claude-gate-{'d' * 32}-{region}"
                if grant:
                    events = self.fake.events[started:]
                    buckets = {name: remote}
                    if cpu_run:
                        buckets[input_bucket] = region
                    self.assertEqual(self.fake.regional_buckets, buckets)
                    self.assertIn('head-bucket', events)
                    self.assertEqual('create-bucket' in events, copied or case == 'concurrent create')
                    if case == 'next regional run':
                        setup = self.fake.bucket_setup[input_bucket]
                        tag_record = setup['put-bucket-tagging']
                        tags = ledger.rows(gpu_trial_records.mapping(tag_record), 'TagSet')
                        bucket = trial.GpuTrialBucket(input_bucket, region)
                        prefix = f'GPU input bucket {input_bucket} in {region}'
                        for ready in (True, False):
                            with self.subTest(bucket_ready=ready):
                                changed = Event()
                                log = TransferWaitLog({f'{prefix} waits for trial setup': changed})
                                call_start = len(self.fake.events)
                                with ThreadPoolExecutor(max_workers=1) as workers, redirect_stderr(log):
                                    with self.book.gpu_bucket_setup(region, input_bucket, trial='setup',
                                                                    clock=self.fake.clock):
                                        if not ready:
                                            setup['put-bucket-tagging'] = {'TagSet': [tag for tag in tags if tag['Key'] != 'Name']}
                                        try:
                                            prepared = workers.submit(self.worker.prepare_input_bucket,
                                                trial.GpuTrialBucket('fixture-bucket', home), 'd' * 32, region, trial='ready')
                                            if ready:
                                                self.assertEqual(prepared.result(timeout=TEST_HANG_GUARD_SECS), bucket)
                                            else:
                                                self.assertTrue(changed.wait(TEST_HANG_GUARD_SECS), log.getvalue())
                                        finally:
                                            setup['put-bucket-tagging'] = tag_record
                                    self.assertEqual(prepared.result(timeout=TEST_HANG_GUARD_SECS), bucket)
                                calls = ['get-caller-identity', 'head-bucket', 'get-bucket-tagging']
                                self.assertEqual(self.fake.events[call_start:],
                                                 calls if ready else [*calls, 'head-bucket', 'get-bucket-tagging'])
                                if not ready:
                                    self.assertRegex(log.getvalue(), rf'{re.escape(prefix)} waited \d+\.\d{{2}} s')
                    if case == 'concurrent create':
                        bucket_operations = {'head-bucket', 'create-bucket', 'get-bucket-tagging'}
                        self.assertEqual([event for event in events if event in bucket_operations],
                                         ['head-bucket', 'head-bucket', 'create-bucket', 'head-bucket', 'get-bucket-tagging'])
                    objects = self.fake.regional_objects[input_bucket]
                    prefix = trial.GPU_TRIAL_REQUEST_PREFIX + trial_id + '/'
                    manifest = ledger.mapping(cast(object, json.loads(objects[prefix + 'manifest.json'])))
                    keys = {kind: trial.gpu_shared_input_key(kind, ledger.text(ledger.mapping(manifest['sha256']), kind))
                            for kind in ('closure.export', 'source.tar', 'cargo-home.tar')}
                    closure_key = keys['closure.export']
                    self.assertEqual(objects[closure_key], self.fake.objects[closure_key])
                    self.assertEqual(events.count('complete-multipart-upload'), int(copied))
                    copies = self.fake.copies if not cpu_run else [
                        copy for copy in self.fake.copies if copy[1] == input_bucket]
                    self.assertEqual(copies, [('fixture-bucket', input_bucket, closure_key)] * 3)
                    expected = [prefix + 'manifest.json', prefix + 'payload.tar']
                    if copied:
                        expected += [keys['source.tar'], keys['cargo-home.tar']]
                    self.assertCountEqual(self.fake.put_locations[puts:], [(region, input_bucket, key) for key in expected])
                    launch, = self.fake.launches[launches:]
                    downloads = {words[1]: urlsplit(words[-1]) for line in ledger.text(launch, 'UserData').splitlines()
                                 if line.startswith('download ') and (words := shlex.split(line))}
                    for kind, key in {**keys, 'payload.tar': prefix + 'payload.tar'}.items():
                        self.assertEqual(downloads[kind].hostname, f'{input_bucket}.s3.{region}.amazonaws.com')
                        self.assertEqual(downloads[kind].path, '/' + key)
                    size_bytes = len(objects[closure_key])
                    self.assertEqual(booking.gpu_bundle_transfer,
                                     ledger.GpuBundleTransfer(size_bytes, Decimal(size_bytes) * Decimal('0.00000000002'))
                                     if copied else ledger.NoGpuBundleTransfer())
                    online = gpu_trial_records.read_json(aws_config.gpu_trial_root() / trial_id / 'online.json')
                    self.assertEqual((online['bucket'], online['bucket_region'], online['result_bucket']),
                                     (input_bucket, region, 'fixture-bucket'))
                    routes = [row.route for row in saved.gpu_closure_copies[charge_start:]]
                    self.assertEqual(routes, [ledger.GpuClosureCopyRoute(home, region)] if copied else [])
                elif region != home:
                    self.assertIn('Use the home bucket', errors)
                    self.assertEqual(self.fake.regional_buckets, {name: remote} if cpu_run else {})
                    if region == long_region:
                        self.assertIn('exceeds 63 characters', errors)
                        self.assertNotIn('create-bucket', self.fake.events[started:])
                    prefix = trial.GPU_TRIAL_REQUEST_PREFIX + trial_id + '/'
                    manifest = ledger.mapping(cast(object, json.loads(self.fake.objects[prefix + 'manifest.json'])))
                    hashes = ledger.mapping(manifest['sha256'])
                    keys = [trial.gpu_shared_input_key(name, ledger.text(hashes, name))
                            for name in ('closure.export', 'source.tar', 'cargo-home.tar')]
                    size_bytes = sum(len(self.fake.objects[key]) for key in [prefix + 'payload.tar', *keys])
                    self.assertEqual(booking.gpu_bundle_transfer,
                                     ledger.GpuBundleTransfer(size_bytes, Decimal(size_bytes) * Decimal('0.00000000002')))
                else:
                    self.assertEqual(booking.gpu_bundle_transfer, ledger.NoGpuBundleTransfer())
                self.assert_saved_download(aws_config.gpu_trial_root() / trial_id, booking,
                                           ('closure.export', 'payload.tar', 'source.tar', 'cargo-home.tar'))

        for failure in ('create refused', 'part interrupted', 'worker stopped after copy', 'home seed'):
            with self.subTest(copy=failure):
                with closure.open('ab') as stream:
                    _ = stream.write(failure.encode())
                ledger.mapping(self.fake.manifest['sha256'])['closure.export'] = trial.digest(closure)
                events = len(self.fake.events)
                charge_start = len(self.book.read_snapshot().gpu_closure_copies)
                self.fake.refuse_copy_create = failure == 'create refused'
                self.fake.fail_copy_part = 2 if failure == 'part interrupted' else 0
                self.fake.stop_after_copy = failure == 'worker stopped after copy'
                if self.fake.stop_after_copy:
                    with self.assertRaisesRegex(KeyboardInterrupt, 'after S3 completes the copy'):
                        _ = self.nextest_cli((size,), ('--test', 'shader_variants'), Pinned(remote), resumable=True)
                    pending, = self.book.read_snapshot().gpu_closure_copies[charge_start:]
                    self.assertIsInstance(pending.state, ledger.GpuClosureCopyPending)
                    self.fake.stop_after_copy = False
                    code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'), Pinned(remote))
                    self.assertEqual(code, 0, errors)
                    snapshot = self.book.read_snapshot()
                    charge, = snapshot.gpu_closure_copies[charge_start:]
                    self.assertEqual(charge.identity, pending.identity)
                    self.assertEqual(charge.transfer, pending.transfer)
                    self.assertIsInstance(charge.state, ledger.GpuClosureCopyCompleted)
                    reused = snapshot.gate_reservations[-1]
                    self.assertNotEqual(reused.trial, charge.trial)
                    self.assertEqual(reused.gpu_bundle_transfer, ledger.NoGpuBundleTransfer())
                    self.assertEqual(self.fake.events[events:].count('create-multipart-upload'), 1)
                    continue
                if failure == 'home seed':
                    code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'), Pinned(remote))
                    self.assertEqual(code, 0, errors)
                    checksum = trial.digest(closure)
                    check_transfer_log(errors, 'closure', checksum, 'upload', home, '0.01')
                    check_transfer_log(errors, 'closure', checksum, 'copy', remote, '0.01')
                    self.assertLess(errors.index(f'upload to {home} done'), errors.index(f'copy to {remote} started'))
                    continue
                if failure == 'part interrupted':
                    source = self.folder / 'source.tar'
                    source_key = trial.gpu_shared_input_key(source.name, trial.digest(source))
                    del self.fake.regional_objects[name][source_key]
                    closure_key = trial.gpu_shared_input_key(closure.name, trial.digest(closure))
                    self.fake.objects[closure_key] = closure.read_bytes()
                    upload_started, copy_aborted = Event(), Event()
                    put_start = len(self.fake.put_locations)
                    launch_start = len(self.fake.launches)

                    def copy_during_upload(bucket: str, key: str) -> None:
                        require_copy_reservation(bucket, key)
                        self.assertTrue(upload_started.wait(TEST_HANG_GUARD_SECS))

                    def upload_during_copy(path: Path) -> None:
                        if path.name == 'source.tar':
                            upload_started.set()
                            self.assertTrue(copy_aborted.wait(TEST_HANG_GUARD_SECS))

                    with (mock.patch.object(self.fake, 'on_copy_start', new=copy_during_upload),
                          mock.patch.object(self.fake, 'on_put_path', new=upload_during_copy),
                          mock.patch.object(self.fake, 'on_copy_abort', new=copy_aborted.set)):
                        code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'), Pinned(remote), resumable=True)
                    self.assertEqual(self.fake.put_locations[put_start:], [(remote, name, source_key)])
                    self.assertEqual(self.fake.launches[launch_start:], [])
                else:
                    code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'), Pinned(remote), resumable=True)
                self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT, errors)
                charges = self.book.read_snapshot().gpu_closure_copies[charge_start:]
                if failure == 'create refused':
                    self.assertIn('create-multipart-upload: AccessDenied', errors)
                    self.assertEqual(charges, [])
                    self.assertNotIn('upload-part-copy', self.fake.events[events:])
                else:
                    self.assertIn('upload-part-copy: TimeoutExpired', errors)
                    self.assertIn('abort-multipart-upload', self.fake.events[events:])
                    charge, = charges
                    self.assertIsInstance(charge.state, ledger.GpuClosureCopyCompleted)
                    self.assertEqual(charge.transfer, ledger.GpuBundleTransfer(10 * 1024**2, Decimal('.0002097152')))

        setup = self.fake.bucket_setup[name]
        source = ledger.mapping(cast(object, json.loads(deploy.TEMPLATE.read_text())))
        resources = ledger.mapping(source['Resources'])
        bucket = ledger.mapping(ledger.mapping(resources['GateBucket'])['Properties'])
        self.assertEqual(setup['put-public-access-block'], bucket['PublicAccessBlockConfiguration'])
        encryption = ledger.rows(ledger.mapping(bucket['BucketEncryption']), 'ServerSideEncryptionConfiguration')[0]
        self.assertEqual(ledger.rows(ledger.mapping(setup['put-bucket-encryption']), 'Rules'),
                         ({'ApplyServerSideEncryptionByDefault': encryption['ServerSideEncryptionByDefault']},))
        lifecycle = ledger.rows(ledger.mapping(bucket['LifecycleConfiguration']), 'Rules')[0]
        rule = ledger.rows(ledger.mapping(setup['put-bucket-lifecycle-configuration']), 'Rules')[0]
        self.assertEqual(rule, {'ID': lifecycle['Id'], 'Status': lifecycle['Status'], 'Filter': {'Prefix': ''},
            'Expiration': {'Days': conf.read('cloud_gate').whole('artifact_days')},
            'AbortIncompleteMultipartUpload': lifecycle['AbortIncompleteMultipartUpload']})
        tags = {ledger.text(tag, 'Key'): tag['Value']
                for tag in ledger.rows(ledger.mapping(setup['put-bucket-tagging']), 'TagSet')}
        account = conf.read(self.settings)
        self.assertEqual(tags, {account.text('cost_explorer_tag_key'): account.text('cost_explorer_tag_value'),
                               'GateDeployment': self.deployment['deployment_id'],
                               'Workload': 'cloud-claude-gate', 'Name': 'cloud-claude-gate'})
        policy = ledger.mapping(ledger.mapping(resources['GateBucketPolicy'])['Properties'])
        home_tls, = ledger.rows(ledger.mapping(policy['PolicyDocument']), 'Statement')
        regional_tls, = ledger.rows(ledger.mapping(setup['put-bucket-policy']), 'Statement')
        self.assertEqual(regional_tls, {**home_tls, 'Resource': [f'arn:aws:s3:::{name}', f'arn:aws:s3:::{name}/*']})
        cost_key = account.text('cost_explorer_tag_key')
        for tag_value in (None, 'wrong cost tag'):
            with self.subTest(cost_tag=tag_value):
                without_cost_tag = {key: value for key, value in tags.items() if key != cost_key}
                if tag_value is not None:
                    without_cost_tag[cost_key] = tag_value
                setup['put-bucket-tagging'] = {
                    'TagSet': [{'Key': key, 'Value': value} for key, value in without_cost_tag.items()]}
                put_start = len(self.fake.put_locations)
                event_start = len(self.fake.events)
                code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'), Pinned(remote))
                self.assertEqual(code, 0, errors)
                self.assertEqual([line for line in errors.splitlines() if 'cost tag' in line],
                                 [f'The GPU input bucket {name} has a missing or incorrect cost tag. Use the home bucket.'])
                self.assertFalse(any(bucket == name for _, bucket, _ in self.fake.put_locations[put_start:]))
                self.assertNotIn('complete-multipart-upload', self.fake.events[event_start:])
                download = next(line for line in ledger.text(self.fake.launches[-1], 'UserData').splitlines()
                                if line.startswith('download closure.export '))
                self.assertEqual(urlsplit(shlex.split(download)[-1]).hostname, f'fixture-bucket.s3.{home}.amazonaws.com')

        for local_inputs in (True, False):
            with self.subTest(resume_with_local_inputs=local_inputs), tempfile.TemporaryDirectory(dir=aws_config.gpu_trial_root()) as directory:
                folder = Path(directory)
                _ = shutil.copytree(self.folder, folder, dirs_exist_ok=True)
                request = trial.HanaGpuRequest(('--test', 'shader_variants'), (size,), Pinned(remote))
                manifest = {**self.fake.manifest, 'trial': folder.name, 'hana_nextest': request.fields()}
                trial.write_json(folder / 'manifest.json', manifest)
                setup['put-bucket-tagging'] = {'TagSet': [{'Key': key, 'Value': value} for key, value in tags.items()]}
                self.fake.fail_head_suffix = '/payload.tar'
                with redirect_stdout(StringIO()), self.assertRaisesRegex(AwsUnavailable, 'head-object: SlowDown'):
                    if local_inputs:
                        self.worker.run_trial(folder, self.deployment, manifest)
                    else:
                        self.worker.execute(folder, self.deployment)
                self.fake.fail_head_suffix = ''
                online_path = folder / 'online.json'
                saved_online = online_path.read_bytes()
                online = gpu_trial_records.read_json(online_path)
                self.assertEqual(ledger.mapping(online['confirmed_inputs'])['bucket'], {'name': name, 'region': remote})
                self.assertEqual((folder / 'closure.export').is_file(), local_inputs)
                setup['put-bucket-tagging'] = {'TagSet': [{'Key': key, 'Value': value} for key, value in tags.items()
                                                        if key != cost_key]}
                launches = len(self.fake.launches)
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    if local_inputs:
                        self.worker.execute(folder, self.deployment)
                    else:
                        with self.assertRaisesRegex(ValueError, 'Ohio GPU input fallback.*Start a new GPU trial'):
                            self.worker.execute(folder, self.deployment)
                if local_inputs:
                    resumed = gpu_trial_records.read_json(online_path)
                    self.assertEqual(resumed['bucket'], 'fixture-bucket')
                    confirmation = ledger.mapping(resumed['confirmed_inputs'])
                    self.assertEqual(confirmation['bucket'], {'name': 'fixture-bucket', 'region': home})
                    objects = ledger.mapping(confirmation['objects'])
                    self.assertEqual(objects, {key: hashlib.sha256(self.fake.objects[key]).hexdigest() for key in objects})
                    launch, = self.fake.launches[launches:]
                    download = next(line for line in ledger.text(launch, 'UserData').splitlines()
                                    if line.startswith('download closure.export '))
                    self.assertEqual(urlsplit(shlex.split(download)[-1]).hostname, f'fixture-bucket.s3.{home}.amazonaws.com')
                else:
                    self.assertEqual(online_path.read_bytes(), saved_online)
                    self.assertEqual(self.fake.launches[launches:], [])
                    setup['put-bucket-tagging'] = {'TagSet': [{'Key': key, 'Value': value} for key, value in tags.items()]}
                    with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                        self.worker.execute(folder, self.deployment)
                    launch, = self.fake.launches[launches:]
                    download = next(line for line in ledger.text(launch, 'UserData').splitlines()
                                    if line.startswith('download closure.export '))
                    self.assertEqual(urlsplit(shlex.split(download)[-1]).hostname, f'{name}.s3.{remote}.amazonaws.com')

    def test_hana_region_pin_takes_no_other_region(self) -> None:
        size = 'g6.2xlarge'
        first, second, _third = conf.read('cloud_gate').words('spot_candidate_regions')
        self.fake.quotas = {first: 8, second: 8}
        self.fake.live_prices = {(first, size): Decimal('.2'), (second, size): Decimal('.4')}
        self.fake.launch_errors[second, size] = (
            'An error occurred (MaxSpotInstanceCountExceeded) when calling the RunInstances operation: fixture')
        for region, text in ((second, 'MaxSpotInstanceCountExceeded'),
                             ('xx-none-1', '--region xx-none-1 is not a gate deployment region')):
            with self.subTest(region=region):
                code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'), Pinned(region))
                self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT, errors)
                self.assertIn(text, errors)
                self.assertEqual({row.region for row in self.book.read_snapshot().gate_reservations} - {second}, set())
        archive = trial.StoredHanaArchive('a' * 40, 'b' * 40, 'fixture-bucket',
            f'requests/gpu-size-trial/archive-build/{"c" * 64}/hana-tests.tar.zst',
            first, 'd' * 64, 15, 7.5, 1.25)
        attempts = list(self.fake.launch_requests)
        bookings = self.book.read_snapshot().gate_reservations
        code, output, errors = self.archive_run_cli(size, replace(archive, archive_region=second))
        self.assertEqual((code, output), (1, ''))
        self.assertIn('HanaArchiveRegionMismatch', errors)
        self.assertEqual(self.fake.launch_requests, attempts)
        self.assertEqual(self.book.read_snapshot().gate_reservations, bookings)

    def test_hana_budget_includes_the_backstop_before_launch(self) -> None:
        size = 'g6.2xlarge'
        override_fixture_settings(conf.path('cloud_gate'), 'gpu_size_trial_limit_usd=2.57')
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
        self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT, errors)
        self.assertIn('gpu_size_trial_limit_usd', errors)
        self.assertEqual(self.fake.launches, [])
        self.assertEqual(self.book.read_snapshot().gate_reservations, [])

        cpu = 'c7a.4xlarge'
        remote = 'us-east-2'
        self.fake.quotas = {remote: 16}
        self.fake.live_prices = {(remote, cpu): Decimal('.15')}
        self.deployment['instance_types'] = [cpu]
        trial.write_json(self.root / 'targets/aws/gate-deployment.json', self.deployment)
        # The second limit detects one missing multipart write.
        for limit in ('3.388', '3.389906'):
            with self.subTest(archive='cross-region multipart reserve', limit=limit):
                override_fixture_settings(conf.path('cloud_gate'), 'gpu_size_trial_limit_usd=' + limit)
                code, output, errors = self.archive_cli(cpu)
                self.assertEqual((code, output), (1, ''))
                self.assertIn('gpu_size_trial_limit_usd', errors)
                self.assertEqual(self.fake.launches, [])
                self.assertEqual(self.book.read_snapshot().gate_reservations, [])

    def test_launch_only_settles_documented_first_attempt_refusals(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        for error_code, retries, absent in (
                ('UnauthorizedOperation', 0, True), ('MaxSpotInstanceCountExceeded', 0, True),
                ('UnauthorizedOperation', 1, False), ('500', 0, False), ('503', 0, False),
                ('InternalError', 0, False), ('ServiceUnavailable', 0, False),
                ('InsufficientInstanceCapacity', 0, True), ('InsufficientInstanceCapacity', 1, False),
                ('SpotMaxPriceTooLow', 0, False)):
            with self.subTest(error_code=error_code, retries=retries):
                self.fake.launch_error = (f'aws: [ERROR]: An error occurred ({error_code}) when calling the '
                                          f'RunInstances operation (reached max retries: {retries}): fixture detail')
                before = len(self.fake.events)
                code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
                self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT)
                if error_code == 'InsufficientInstanceCapacity' and retries == 0:
                    self.assertIn('No Hana GPU Spot offer has capacity', errors)
                    self.assertIn('(InsufficientInstanceCapacity)', errors)
                else:
                    self.assertIn(f'run-instances: {error_code}', errors)
                self.assertEqual(self.fake.launch_attempt_limit, '1')
                booking = self.book.read_snapshot().gate_reservations[-1]
                launch_event = self.fake.events.index('run-instances', before)
                self.assertEqual(any(event > launch_event for event in self.fake.discoveries), not absent)
                if absent:
                    self.assertIsInstance(booking.state, ledger.GateAbsent)
                else:
                    self.assertIsInstance(booking.state, ledger.GateLaunchPending)
                    self.book.resolve_gate(booking.attempt, ledger.GateAbsent(int(self.fake.now)))

    def test_nextest_lists_the_exact_result_before_download(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        self.fake.lose_nextest_result = True
        attempt = ''

        def launched(value: str) -> None:
            nonlocal attempt
            attempt = value
            self.fake.objects[f'artifacts/gpu-size-trial/{attempt}/finished.json.extra'] = b'fixture'

        def publish(seconds: float) -> None:
            self.fake.pause(seconds)
            self.fake.lose_nextest_result = False
            self.fake.results(attempt, size)

        self.fake.on_launch = launched
        with mock.patch.object(self.worker.gates, 'pause', side_effect=publish):
            code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
        self.assertEqual(code, 0, errors)
        self.assertEqual(self.fake.events.count('list-objects-v2:finished.json'), 2)
        self.assertEqual(self.fake.events.count('get-object:finished.json'), 1)

    def test_nextest_preserves_result_list_and_download_errors(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        for list_fails in (True, False):
            with self.subTest(list_fails=list_fails):
                self.fake.result_list_error = '403' if list_fails else ''
                self.fake.fail_result = not list_fails
                code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
                self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT, errors)
                message = 'list-objects-v2: 403' if list_fails else 'get-object: AccessDenied'
                self.assertIn(message, errors)

    def test_nextest_reads_a_result_once_more_after_the_stop_time(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        for size_delivery in ('legacy', 'sidecar', 'missing sidecar'):
            with self.subTest(size_delivery=size_delivery):
                self.fake.lose_nextest_result = True
                self.fake.nextest_start_failure = None
                deadline = self.fake.now + 90 * 60
                attempt = ''
                event_start = len(self.fake.events)

                def launched(value: str) -> None:
                    nonlocal attempt
                    attempt = value
                    self.fake.now = deadline - 61

                def publish(seconds: float) -> None:
                    self.fake.now += .5
                    self.assertLess(self.fake.now, deadline)
                    self.fake.lose_nextest_result = False
                    self.fake.results(attempt, size)
                    self.fake.nextest_start_failure = 'Download GPU payload failed'
                    self.fake.report_progress(attempt)
                    if size_delivery != 'legacy':
                        prefix = trial.GPU_TRIAL_ARTIFACT_PREFIX + attempt + '/'
                        key = prefix + 'finished.json'
                        result = gpu_trial_records.mapping(cast(object, json.loads(self.fake.objects[key])))
                        result['sizes_follow'] = True
                        self.fake.objects[key] = json.dumps(result).encode()
                        if size_delivery == 'sidecar':
                            self.fake.objects[prefix + 'sizes.json'] = json.dumps(
                                {'cargo_target_bytes': 2_500_000_000, 'nextest_archive_bytes': 750_000_000}).encode()
                    self.fake.pause(seconds)

                self.fake.on_launch = launched
                with mock.patch.object(self.worker.gates, 'pause', side_effect=publish) as pause:
                    code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
                self.assertEqual(code, 0, errors)
                pause.assert_called_once()
                self.assertGreaterEqual(self.fake.now, deadline)
                events = self.fake.events[event_start:]
                self.assertEqual(events.count('list-objects-v2:finished.json'), 2)
                self.assertEqual(events.count('get-object:finished.json'), 1)
                self.assertEqual(events.count('get-object:sizes.json'), int(size_delivery != 'legacy'))
                if size_delivery == 'sidecar':
                    self.assertIn('Cargo target 2.50 GB, nextest archive 0.75 GB', errors)
                elif size_delivery == 'missing sidecar':
                    self.assertIn('Cargo target —, nextest archive —', errors)

    def test_nextest_uses_the_gpu_result_poll_interval(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        self.fake.result_missing_codes = ['404', 'NoSuchKey']

        with mock.patch.object(self.worker.gates, 'pause', wraps=self.fake.pause) as pause:
            code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))

        self.assertEqual(code, 0, errors)
        self.assertEqual(pause.call_args_list, [mock.call(10), mock.call(10)])
        self.assertIn('Cargo target —, nextest archive —', errors)

        cases = (
            (True, 750_000_000, '0.75 GB', 'legacy'),
            (False, None, '—', 'legacy'),
            (True, 750_000_000, '0.75 GB', 'delayed'),
            (False, None, '—', 'missing'),
        )
        for seen_test_start, archive_bytes, archive_size, size_delivery in cases:
            with self.subTest(seen_test_start=seen_test_start, archive_bytes=archive_bytes, size_delivery=size_delivery):
                launch_at = int(self.fake.now)
                self.fake.launch_time = datetime.fromtimestamp(launch_at, UTC).isoformat()
                self.fake.lose_nextest_result = True
                observed = [('import', 60), ('build start', 120), ('build start', 180)]
                if seen_test_start:
                    observed.append(('test start', 360))
                observed.append(('end', 540))
                reports = iter(observed)
                pending_sizes: dict[str, bytes] = {}

                def report_step(key: str) -> None:
                    step, offset = next(reports)
                    self.fake.now = launch_at + offset
                    self.fake.objects[key] = json.dumps({'step': step, 'at': self.fake.now, 'line': ''}).encode()
                    if step == 'end':
                        attempt = key.split('/')[-2]
                        self.fake.lose_nextest_result = False
                        self.fake.results(attempt, size)
                        finished = trial.GPU_TRIAL_ARTIFACT_PREFIX + attempt + '/finished.json'
                        document = gpu_trial_records.mapping(cast(object, json.loads(self.fake.objects[finished])))
                        document['steps'] = {
                            'launch': launch_at, 'import': launch_at + 60, 'build start': launch_at + 120,
                            'test start': launch_at + 360, 'end': launch_at + 540,
                        }
                        document['finished'] = launch_at + 550
                        sizes = {'cargo_target_bytes': 2_500_000_000}
                        if archive_bytes is not None:
                            sizes['nextest_archive_bytes'] = archive_bytes
                        if size_delivery == 'legacy':
                            document.update(sizes)
                        else:
                            document['sizes_follow'] = True
                            if size_delivery == 'delayed':
                                pending_sizes[finished.removesuffix('finished.json') + 'sizes.json'] = json.dumps(sizes).encode()
                        self.fake.objects[finished] = json.dumps(document).encode()

                def publish_sizes(seconds: float) -> None:
                    self.fake.objects.update(pending_sizes)
                    self.fake.pause(seconds)

                self.fake.on_progress_download = report_step
                with mock.patch.object(self.worker.gates, 'pause', new=publish_sizes):
                    code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))

                self.assertEqual(code, 0, errors)
                target_size = '—' if size_delivery == 'missing' else '2.50 GB'
                self.assertEqual([line for line in errors.splitlines() if line.startswith('GPU step times')],
                                 ['GPU step times — setup 2.0 min, compile 4.0 min, test 3.0 min, '
                                  + f'Cargo target {target_size}, nextest archive {archive_size}'])
                trial_id = ledger.text(self.fake.manifest, 'trial')
                attempt = self.fake.launch_requests[-1][3]
                box = gpu_trial_records.gpu_box(aws_config.gpu_trial_root() / trial_id, trial_id, size, attempt)
                self.assertEqual(gpu_trial_records.read_json(box / 'steps.json'),
                                 {'launch': launch_at, 'import': launch_at + 60, 'build start': launch_at + 120,
                                  'test start': launch_at + 360, 'end': launch_at + 540})

    def test_nextest_publishes_the_samples_the_box_reports(self) -> None:
        instance = 'i-fixture'
        self.fake.instances[instance] = 'running'
        self.worker.gates.size_vcpus = 8
        samples = {'ram_used_bytes': 7_539_507_200, 'tests_done': 770, 'tests_total': 1395}
        for name, fields, authorized, guest_delay, blocked_sample in (
            ('legacy boot', {}, True, 0, ''),
            ('samples', samples, True, 0, ''),
            ('no sidecar', samples, False, 0, ''),
            ('guest clock behind', samples, True, 30, ''),
            ('retry memory write', samples, True, 0, 'memory'),
            ('retry counter write', samples, True, 0, 'counter'),
        ):
            with self.subTest(name=name):
                started = int(self.fake.now)
                box = self.root / name
                box.mkdir()
                sidecar = box / 'placement.json'
                self.worker.progress_sidecar = sidecar if authorized else trial.NO_GPU_PROGRESS_SIDECAR
                prefix = trial.GPU_TRIAL_ARTIFACT_PREFIX + 'fixture-attempt'
                self.fake.objects[prefix + '/progress.json'] = json.dumps({
                    'step': 'test start' if fields else 'boot', 'at': started - guest_delay, 'line': '', **fields,
                }).encode()
                finished_key = prefix + '/finished.json'
                result = b'{"status":"complete"}'
                memory_path = remote_use.use_path(sidecar)
                counter_path = progress_profile.progress_path(sidecar, 'json')
                if blocked_sample:
                    _ = self.fake.objects.pop(finished_key, None)
                    blocked_path = memory_path if blocked_sample == 'memory' else counter_path
                    blocked_path.mkdir()
                else:
                    self.fake.objects[finished_key] = result

                def finish_next_poll(seconds: float) -> None:
                    if blocked_sample == 'memory':
                        self.assertTrue(counter_path.is_file())
                        memory_path.rmdir()
                    else:
                        self.assertTrue(memory_path.is_file())
                        counter_path.rmdir()
                    self.fake.objects[finished_key] = result
                    self.fake.pause(seconds)

                with mock.patch.object(self.worker.gates, 'pause', side_effect=finish_next_poll) as pause:
                    self.worker.collect_nextest(box,
                        {'attempt': 'fixture-attempt', 'started': started, 'stop_at': started + 60},
                        {'region': self.fake.region, 'bucket': 'fixture-bucket', 'bucket_region': self.fake.region},
                        10, instance=instance)
                self.assertEqual(pause.call_count, int(bool(blocked_sample)))
                use = remote_use.read(sidecar)
                counter = progress_profile.read_counter(sidecar)
                if fields and authorized:
                    self.assertEqual(use, remote_use.RemoteUse(8, samples['ram_used_bytes'],
                        remote_use.PidNotReported(), self.fake.clock(), region=self.fake.region))
                    self.assertEqual(counter, progress_profile.ProgressCounter('test:1', 770, 1395))
                else:
                    self.assertIsInstance(use, remote_use.NoRemoteUse)
                    self.assertIsInstance(counter, progress_profile.NoCounter)

    def test_nextest_returns_a_result_published_during_the_progress_download(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        override_fixture_settings(conf.path('cloud_gate'), 'gpu_size_trial.boot_report_minutes=1')
        for start_failure in (None, 'Download GPU payload failed'):
            with self.subTest(start_failure=start_failure):
                self.fake.lose_nextest_result = True
                self.fake.nextest_start_failure = start_failure

                def publish_result(key: str) -> None:
                    if start_failure is None:
                        # The listed object disappears before S3 can return it.
                        del self.fake.objects[key]
                    attempt = key.split('/')[-2]
                    self.fake.lose_nextest_result = False
                    self.fake.results(attempt, size)

                self.fake.on_progress_download = publish_result
                code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))

                self.assertEqual(code, 0, errors)
                self.assertNotIn('the worker ended it early', errors)

    def test_nextest_checks_again_when_the_first_progress_read_crosses_the_boot_deadline(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        self.fake.silent_nextest_box = True
        self.fake.lose_nextest_result = True
        self.fake.launch_seconds = 59
        override_fixture_settings(conf.path('cloud_gate'), 'gpu_size_trial.boot_report_minutes=1')
        started = self.fake.now
        reads: list[float] = []

        def publish_progress(key: str) -> None:
            reads.append(self.fake.now - started)
            if len(reads) == 1:
                self.fake.now += 2
                attempt = key.split('/')[-2]
                self.fake.report_progress(attempt)

        def publish_result(key: str) -> None:
            attempt = key.split('/')[-2]
            self.fake.lose_nextest_result = False
            self.fake.results(attempt, size)

        self.fake.on_progress_list = publish_progress
        self.fake.on_progress_download = publish_result
        code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))

        self.assertEqual(code, 0, errors)
        self.assertEqual(reads, [59, 61])

    def test_nextest_collects_results_after_s3_reports_missing_object(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        self.fake.result_missing_codes = ['404', 'NoSuchKey']
        code, output, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
        self.assertEqual(code, 0, errors)
        self.assertEqual(gpu_trial_records.mapping(cast(object, json.loads(output)))['exit_code'], 0)
        self.assertEqual(self.fake.events.count('get-object:finished.json'), 3)

    def test_reclaimed_nextest_ends_without_a_retry_and_closes_the_booking(self) -> None:
        sizes = ('g6.2xlarge', 'g4dn.2xlarge')
        self.fake.live_prices = {(self.fake.region, sizes[0]): Decimal('.44'),
                                 (self.fake.region, sizes[1]): Decimal('.60')}
        self.fake.lose_nextest_result = True
        self.fake.state_reason = {'Code': 'Server.SpotInstanceTermination', 'Message': 'Spot capacity was reclaimed'}
        started = int(self.fake.now)

        def reclaim(seconds: float) -> None:
            self.fake.instances['i-fixture-1'] = 'terminated'
            self.fake.pause(seconds)

        with (mock.patch.object(self.worker.gates, 'pause', side_effect=reclaim) as pause,
              mock.patch.object(self.worker.gates, 'start_reconcile') as reconcile):
            code, output, errors = self.nextest_cli(sizes, ('--test', 'shader_variants'))

        self.assertEqual((code, output), (trial.NEXTEST_INFRASTRUCTURE_EXIT, ''))
        self.assertIn('Spot reclaimed: Spot capacity was reclaimed', errors)
        pause.assert_called_once_with(10)
        reconcile.assert_called_once_with()
        self.assertEqual(len(self.fake.launch_requests), 1)
        booking, = self.book.read_snapshot().gate_reservations
        self.assertEqual(booking.state, ledger.GateTerminated(started + 70, 'i-fixture-1'))
        self.assertFalse(ledger.gate_is_open(booking))

    def test_nextest_starts_reconciliation_when_a_box_is_still_shutting_down(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        self.fake.lose_nextest_result = True
        self.fake.unconfirmed = True
        self.fake.state_reason = {'Code': 'Client.UserInitiatedShutdown', 'Message': 'Shutdown requested'}

        def shut_down(_region: str, instance: str) -> None:
            self.fake.instances[instance] = 'shutting-down'

        self.fake.on_instance_read = shut_down
        with (mock.patch.object(self.worker.gates, 'start_reconcile',
                  side_effect=lambda: cloud_gate.GateWorker.start_reconcile(self.worker.gates)),
              mock.patch.object(cloud_gate, 'start_reconcile_service') as reconcile):
            code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))

        self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT)
        self.assertIn('The GPU box ended: Shutdown requested', errors)
        reconcile.assert_called_once()
        booking, = self.book.read_snapshot().gate_reservations
        self.assertIsInstance(booking.cleanup, ledger.GateCleanupPending)
        self.assertTrue(ledger.gate_is_open(booking))

    def test_nextest_keeps_a_result_published_before_the_box_ended(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        self.fake.lose_nextest_result = True

        def finish(region: str, instance: str) -> None:
            self.assertEqual((region, instance), (self.fake.region, 'i-fixture-1'))
            self.assertEqual(self.fake.events[-2], 'list-objects-v2:finished.json')
            self.fake.on_instance_read = lambda _region, _instance: None
            self.fake.lose_nextest_result = False
            attempt = ledger.text(self.fake.launches[-1], 'ClientToken')
            self.fake.results(attempt, size)
            self.fake.instances[instance] = 'shutting-down'

        self.fake.on_instance_read = finish
        with mock.patch.object(self.worker.gates, 'pause', wraps=self.fake.pause) as pause:
            code, output, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))

        self.assertEqual(code, 0, errors)
        self.assertEqual(gpu_trial_records.mapping(cast(object, json.loads(output)))['exit_code'], 0)
        pause.assert_not_called()

    def test_nextest_keeps_polling_after_a_running_state_or_failed_state_read(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        self.fake.lose_nextest_result = True
        state_reads: list[tuple[str, str]] = []

        def read_state(region: str, instance: str) -> None:
            state_reads.append((region, instance))
            if len(state_reads) == 2:
                raise AwsUnavailable('fixture instance state unavailable')

        def publish_after_two_polls(seconds: float) -> None:
            self.fake.pause(seconds)
            if len(state_reads) == 2:
                self.fake.lose_nextest_result = False
                attempt = ledger.text(self.fake.launches[-1], 'ClientToken')
                self.fake.results(attempt, size)

        self.fake.on_instance_read = read_state
        with mock.patch.object(self.worker.gates, 'pause', side_effect=publish_after_two_polls) as pause:
            code, output, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))

        self.assertEqual(code, 0, errors)
        self.assertEqual(gpu_trial_records.mapping(cast(object, json.loads(output)))['exit_code'], 0)
        self.assertEqual(pause.call_args_list, [mock.call(10), mock.call(10)])
        self.assertEqual(state_reads, [(self.fake.region, 'i-fixture-1')] * 4)

    def test_nextest_terminates_a_silent_box_at_the_boot_deadline(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        self.fake.lose_nextest_result = True
        self.fake.silent_nextest_box = True
        self.fake.launch_seconds = 45
        override_fixture_settings(conf.path('cloud_gate'),
            'gpu_size_trial.boot_report_minutes=1\ngpu_size_trial_result_poll_s=60')
        started = int(self.fake.now)

        with mock.patch.object(self.worker.gates, 'pause', wraps=self.fake.pause) as pause:
            code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))

        self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT)
        self.assertIn('The Hana GPU box sent no progress within 1 min of launch; the worker ended it early', errors)
        pause.assert_called_once_with(15)
        booking, = self.book.read_snapshot().gate_reservations
        self.assertIsInstance(booking.state, ledger.GateTerminated)
        assert isinstance(booking.state, ledger.GateTerminated)
        self.assertEqual(booking.state.at, started + 60)
        self.assertEqual(set(self.fake.instances.values()), {'terminated'})
        folder = aws_config.gpu_trial_root() / ledger.text(self.fake.manifest, 'trial')
        self.assertEqual(gpu_trial_records.read_json(folder / 'inputs-removed.json'), {'at': started + 60})

    def test_nextest_terminates_a_box_at_the_next_poll_after_start_fails(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        self.fake.lose_nextest_result = True
        for line in ('Download GPU payload failed', ''):
            with self.subTest(line=line):
                self.fake.nextest_start_failure = None
                started = int(self.fake.now)

                def publish(seconds: float) -> None:
                    self.fake.nextest_start_failure = line
                    attempt = ledger.text(self.fake.launches[-1], 'ClientToken')
                    self.fake.report_progress(attempt)
                    self.fake.pause(seconds)

                with mock.patch.object(self.worker.gates, 'pause', side_effect=publish) as pause:
                    code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))

                self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT)
                detail = f' ({line})' if line else ''
                self.assertIn(f'The Hana GPU box start script failed at 1 min after launch{detail}; '
                              + 'the worker ended it early', errors)
                pause.assert_called_once_with(10)
                booking = self.book.read_snapshot().gate_reservations[-1]
                self.assertIsInstance(booking.state, ledger.GateTerminated)
                assert isinstance(booking.state, ledger.GateTerminated)
                self.assertEqual(booking.state.at, started + 70)
                self.assertEqual(set(self.fake.instances.values()), {'terminated'})

    def test_box_start_failure_ends_the_run_at_the_next_poll(self) -> None:
        self.fake.lose_nextest_result = True
        self.fake.nextest_start_failure = 'error: public store path unavailable'
        started = int(self.fake.now)
        size = self.fake.types[0]
        self.fake.live_prices[(self.fake.region, size)] = Decimal('.44')
        reason = 'The GPU box start script failed at 0 min after launch (error: public store path unavailable)'
        for command in ('run', 'resume'):
            with self.subTest(command=command):
                with self.assertRaisesRegex(ValueError, re.escape(reason)):
                    self.execute()
                self.assertEqual([launch['InstanceType'] for launch in self.fake.launches], [size])
        box = self.folder / 'boxes' / size
        self.assertEqual(gpu_trial_records.read_json(box / 'outcome.json'), {'status': 'start failed', 'reason': reason})
        booking = self.book.read_snapshot().gate_reservations[-1]
        assert isinstance(booking.state, ledger.GateTerminated)
        self.assertEqual(booking.state.at, started + self.fake.launch_seconds)

    def test_nextest_counts_a_successful_retry_as_the_original_test(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        retried = NEXTEST_PASSED.replace(
            '"event":"ok","name":"fixture::shader_variants$draws"',
            '"event":"ok","name":"fixture::shader_variants$draws#2"')
        cases = (
            ('integration target', ('--test', 'shader_variants', '--', 'draws', '--exact'), retried, NEXTEST_PLAN),
            ('workspace', ('--workspace', '--tests', '--no-tests=warn'),
             retried + NEXTEST_PASSED.replace('fixture::shader_variants', 'another_crate::lib'),
             '    Starting 2 tests across 2 binaries\n'),
        )
        for case, arguments, stdout, stderr in cases:
            with self.subTest(case=case):
                self.fake.nextest_stdout, self.fake.nextest_stderr = stdout, stderr
                code, output, errors = self.nextest_cli((size,), arguments)
                self.assertEqual(code, 0, errors)
                result = gpu_trial_records.mapping(cast(object, json.loads(output)))
                self.assertEqual(result['stdout'], stdout)

    def test_expiry_backstop_fits_reservation_and_guest_arms_before_import(self) -> None:
        size = 'g6.2xlarge'
        schedule, timeout = 60, 30
        progress_seconds = 42
        override_fixture_settings(conf.path('cloud_gate'),
            f'expiry_schedule_minutes={schedule}\nexpiry_timeout_s={timeout}\ngpu_size_trial.progress_seconds={progress_seconds}')
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        public_paths = ['/nix/store/' + 'a' * 32 + '-public-a', '/nix/store/' + 'b' * 32 + '-public-b']
        closure = self.folder / 'closure.json'
        trial.write_json(closure, {'roots': ['/nix/store/fixture-system', *public_paths], 'public_paths': public_paths})
        gpu_trial_records.mapping(self.fake.manifest['sha256'])['closure.json'] = trial.digest(closure)
        _ = (self.folder / 'cargo-home/dependency').write_text('fixture crate')
        self.fake.session_token = base64.b64encode(Random(0).randbytes(990)).decode()
        code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
        self.assertEqual(code, 0, errors)
        launch, = self.fake.launches
        booking, = self.book.read_snapshot().gate_reservations
        tag_spec = ledger.rows(launch, 'TagSpecifications')[0]
        tag_expiry = next(int(str(tag['Value'])) for tag in ledger.rows(tag_spec, 'Tags') if tag['Key'] == 'ExpiresAt')
        self.assertLessEqual(tag_expiry + schedule * 60 + timeout, booking.expires)
        bootstrap = ledger.text(launch, 'UserData')
        self.assertLessEqual(len(bootstrap.encode()), 16384)
        root = self.root / 'guest-root'
        tools = self.root / 'guest-commands'
        tools.mkdir()
        for name, script in (('date', f'echo {booking.at}'), ('systemd-run', 'printf "%s\\n" "$@"; exit 1')):
            command = tools / name
            _ = command.write_text('#!/bin/sh\n' + script + '\n')
            command.chmod(0o700)
        bootstrap = bootstrap.replace('export PATH=/run/current-system/sw/bin:$PATH', 'export PATH=' + str(tools) + ':$PATH')
        bootstrap = bootstrap.replace('/var/lib/gpu-size-trial', str(root))
        result = subprocess.run(['sh'], input=bootstrap, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse(root.exists())
        stop = next(int(line.removeprefix('--on-calendar=@')) for line in result.stdout.splitlines()
                    if line.startswith('--on-calendar=@'))
        self.assertEqual(stop, tag_expiry)

        downloads = self.root / 'downloads'
        downloads.mkdir()
        for key, content in self.fake.objects.items():
            if key.startswith(trial.GPU_TRIAL_REQUEST_PREFIX):
                path = downloads / key
                path.parent.mkdir(parents=True, exist_ok=True)
                _ = path.write_bytes(content)
        checksum_command = shutil.which('sha256sum')
        tar_command = shutil.which('tar')
        assert checksum_command is not None and tar_command is not None
        fake = r"""import json, os, subprocess, sys
from pathlib import Path
from urllib.parse import urlsplit
name = Path(sys.argv[0]).name
args = sys.argv[1:]
event = name
status = 0
failure = os.environ.get('FIXTURE_BOOT_FAILURE', '')
if name == 'curl':
    with Path(os.environ['FIXTURE_CURL_CALLS']).open('a') as calls:
        print(json.dumps(args), file=calls)
    if '-T' in args:
        path = Path(args[args.index('-T') + 1])
        record = json.loads(path.read_text())
        event = 'progress ' + record['step']
        assert type(record['at']) is int, record
        if event != 'progress start failed':
            assert record['line'] == '', record
        if event == 'progress runner start':
            assert not path.with_name('progress-sent').is_file()
            if failure == 'runner-progress':
                status = 22
            if '--write-out' in args:
                code = {'runner-progress': '500', 'runner-redirect': '307'}.get(failure, '200')
                print(args[args.index('--write-out') + 1].replace('%{http_code}', code), end='')
        else:
            status = 7
    else:
        destination = Path(args[args.index('-o') + 1])
        event = 'download ' + destination.name
        if failure == 'payload' and destination.name == 'payload.tar':
            status = 22
        else:
            url = next(arg for arg in args if arg.startswith('https://'))
            body = Path(os.environ['FIXTURE_DOWNLOADS'], urlsplit(url).path.lstrip('/')).read_bytes()
            destination.write_bytes(body + b'corrupt' if failure == destination.name else body)
elif name == 'sha256sum':
    checksum = sys.stdin.read()
    event = 'check ' + Path(checksum.split(maxsplit=1)[1].strip()).name
    if failure == 'checksum':
        print(os.environ['FIXTURE_CHECKSUM_FAILURE'])
        print()
        status = 23
    elif failure == 'checksum-bytes':
        sys.stdout.buffer.write(b'Checksum \xfffailed\t at fixture\n\n')
        status = 23
    else:
        status = subprocess.run([os.environ['FIXTURE_SHA256SUM'], *args], input=checksum, text=True).returncode
elif name == 'tar':
    status = subprocess.run([os.environ['FIXTURE_TAR'], *args]).returncode
    if failure in ('closure.json', 'public-paths') and args[1].endswith('/payload.tar'):
        changed = Path(args[-1]) / failure
        changed.write_bytes(changed.read_bytes().splitlines(keepends=True)[0])
elif name == 'nix':
    paths = json.loads(os.environ['FIXTURE_PUBLIC_PATHS'])
    assert args[:5] == ['--extra-experimental-features', 'nix-command', 'copy', '--from', 'https://cache.nixos.org']
    assert args[5:11] == ['--option', 'trusted-public-keys', os.environ['FIXTURE_PUBLIC_KEY'],
                          '--option', 'require-sigs', 'true']
    assert args[11:] == ['--', *paths]
    if failure == 'substitute':
        print(f'copying {paths[0]}', file=sys.stderr)
        print(f'error: substitute for {paths[-1]} is unavailable', file=sys.stderr)
        status = 1
elif name == 'nix-store':
    assert args == ['--import'] and sys.stdin.buffer.read() == b'fixture closure.export'
elif name == 'reboot' and failure == 'reboot':
    status = 77
with Path(os.environ['FIXTURE_BOOT_LOG']).open('a') as log:
    print(event, file=log)
sys.exit(status)
"""
        for name in ('systemd-run', 'curl', 'sha256sum', 'tar', 'nix', 'nix-store', 'switch-to-configuration', 'reboot'):
            command = tools / name
            _ = command.write_text('#!' + sys.executable + '\n' + fake)
            command.chmod(0o700)
        commands = self.root / 'boot-commands'
        curl_calls = self.root / 'curl-calls'
        environment = {**os.environ, 'FIXTURE_BOOT_LOG': str(commands), 'FIXTURE_CURL_CALLS': str(curl_calls),
                       'FIXTURE_DOWNLOADS': str(downloads), 'FIXTURE_SHA256SUM': checksum_command,
                       'FIXTURE_TAR': tar_command, 'FIXTURE_PUBLIC_PATHS': json.dumps(public_paths),
                       'FIXTURE_PUBLIC_KEY': trial.PUBLIC_NIX_KEY}
        bootstrap = bootstrap.replace('/nix/store/fixture-system/bin/switch-to-configuration',
                                      shlex.quote(str(tools / 'switch-to-configuration')))
        result = subprocess.run(['sh'], input=bootstrap, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS,
                                env=environment)
        boot_log = root / 'boot.log'
        self.assertEqual(result.returncode, 0, result.stderr + (boot_log.read_text() if boot_log.is_file() else ''))
        self.assertEqual(commands.read_text().splitlines(), [
            'systemd-run', 'progress boot', 'download payload.tar', 'check payload.tar', 'tar',
            'check closure.json', 'check public-paths',
            'download source.tar', 'check source.tar', 'download cargo-home.tar', 'check cargo-home.tar', 'tar',
            'download closure.export', 'check closure.export', 'nix', 'progress import', 'nix-store',
            'progress reboot', 'switch-to-configuration', 'reboot',
        ])
        self.assertEqual((root / 'source.tar').read_bytes(), (self.folder / 'source.tar').read_bytes())
        self.assertEqual((root / 'cargo-home/dependency').read_text(), 'fixture crate')
        links = gpu_trial_records.read_json(root / 'links.json')
        attempt = ledger.text(launch, 'ClientToken')
        self.assertEqual(urlsplit(ledger.text(links, 'progress')).path,
                         f'/artifacts/gpu-size-trial/{attempt}/progress.json')
        self.assertEqual(int(str(links['progress_seconds'])), progress_seconds)

        run = (root / 'run').read_text()
        self.assertIn('/run/current-system/sw/bin/python3 ./guest.py', run)
        self.assertIn("progress 'start failed'", run)
        run = run.replace('/run/current-system/sw/bin/python3', shlex.quote(sys.executable))
        run = run.replace('/run/current-system/sw/bin:$PATH', shlex.quote(str(tools)) + ':$PATH')
        _ = (root / 'runtime.env').write_text('')
        for guest, status, failure_line in (
                ('  pass\n', 1, 'IndentationError: unexpected indent'),
                ("from pathlib import Path\nPath('progress-sent').touch()\nraise SystemExit(7)\n", 7, ''),
                ('pass\n', 0, '')):
            with self.subTest(guest_exit=status):
                _ = (root / 'guest.py').write_text(guest)
                recorded = commands.read_text().splitlines()
                result = subprocess.run(['bash'], input=run, capture_output=True, text=True,
                                        timeout=TEST_HANG_GUARD_SECS, env=environment)
                self.assertEqual(result.returncode, status, result.stderr)
                events = commands.read_text().splitlines()[len(recorded):]
                if failure_line:
                    self.assertEqual(events, ['progress start failed'], result.stderr)
                    progress = gpu_trial_records.read_json(root / 'progress.json')
                    self.assertEqual((progress['step'], progress['line']), ('start failed', failure_line))
                    args = cast(list[str], json.loads(curl_calls.read_text().splitlines()[-1]))
                    self.assertEqual(args[-1], links['progress'])
                else:
                    self.assertEqual(events, [])

        checksum_failure = 'Checksum "payload" failed at \\fixture'
        substitute_output = (f'copying {public_paths[0]}', f'error: substitute for {public_paths[-1]} is unavailable')
        for failure, status, step, line in (('payload', 1, 'start failed', 'Download GPU payload failed'),
                ('checksum', 23, 'start failed', checksum_failure),
                ('checksum-bytes', 23, 'start failed', 'Checksum failed at fixture'),
                ('substitute', 1, 'start failed', ' '.join(substitute_output)),
                ('reboot', 77, 'reboot', '')):
            with self.subTest(failure=failure):
                failed_root = self.root / f'guest-{failure}'
                failed_commands = self.root / f'boot-commands-{failure}'
                result = subprocess.run(['sh'], input=bootstrap.replace(str(root), str(failed_root)),
                    capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, env={**environment,
                        'FIXTURE_BOOT_LOG': str(failed_commands), 'FIXTURE_BOOT_FAILURE': failure,
                        'FIXTURE_CHECKSUM_FAILURE': checksum_failure})
                self.assertEqual(result.returncode, status, result.stderr)
                events = failed_commands.read_text().splitlines()
                if failure == 'reboot':
                    self.assertEqual(events[-1], 'reboot')
                    self.assertNotIn('progress start failed', events)
                else:
                    self.assertEqual(events[-1], 'progress start failed')
                if failure == 'substitute':
                    self.assertEqual(events[-2:], ['nix', 'progress start failed'])
                    self.assertNotIn('nix-store', events)
                    self.assertIn('\n'.join(substitute_output) + '\n', (failed_root / 'boot.log').read_text())
                progress = gpu_trial_records.read_json(failed_root / 'progress.json')
                self.assertEqual((progress['step'], progress['line']), (step, line))

        for artifact in ('payload.tar', 'source.tar', 'cargo-home.tar', 'closure.export', 'closure.json', 'public-paths'):
            with self.subTest(corrupt=artifact):
                failed_root = self.root / f'corrupt-{artifact}'
                failed_commands = self.root / f'boot-commands-{artifact}'
                result = subprocess.run(['sh'], input=bootstrap.replace(str(root), str(failed_root)),
                    capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, env={**environment,
                        'FIXTURE_BOOT_LOG': str(failed_commands), 'FIXTURE_BOOT_FAILURE': artifact})
                self.assertEqual(result.returncode, 1, result.stderr)
                events = failed_commands.read_text().splitlines()
                self.assertEqual(events[-2:], ['check ' + artifact, 'progress start failed'])
                self.assertNotIn('nix', events)
                self.assertNotIn('nix-store', events)

        for call in curl_calls.read_text().splitlines():
            args = cast(list[str], json.loads(call))
            with self.subTest(curl=args):
                self.assertIn(BOX_CURL_RETRY[0], args)
                option = args.index(BOX_CURL_RETRY[0])
                self.assertEqual(tuple(args[option:option + len(BOX_CURL_RETRY)]), BOX_CURL_RETRY)
                url = next(arg for arg in args if arg.startswith('https://'))
                self.assertEqual(parse_qs(urlsplit(url).query)['X-Amz-Security-Token'], [self.fake.session_token])

        guest = trial.guest_program().replace('/var/lib/gpu-size-trial', str(root))
        (root / 'manifest.json').unlink()
        runtime = root / 'runtime.env'
        for case, setup, upload_failure, events, error in (
                ('missing runtime', None, '', ['progress start failed'], './runtime.env: No such file or directory'),
                ('marker write fails', 'ln -s missing/marker progress-sent\n', '',
                 ['progress runner start', 'progress start failed'], 'progress-sent'),
                ('first PUT fails', '', 'runner-progress',
                 ['progress runner start', 'progress start failed'], 'manifest.json'),
                ('first PUT redirects', '', 'runner-redirect',
                 ['progress runner start', 'progress start failed'], 'manifest.json'),
                ('exit after progress', '', '', ['progress runner start'], 'manifest.json')):
            with self.subTest(case=case):
                if setup is None:
                    runtime.unlink()
                else:
                    _ = runtime.write_text(setup)
                _ = (root / 'guest.py').write_text(guest)
                start = len(commands.read_text().splitlines())
                fixture = {**environment, 'FIXTURE_BOOT_FAILURE': upload_failure}
                result = subprocess.run(['bash'], input=run, capture_output=True, text=True,
                                        timeout=TEST_HANG_GUARD_SECS, env=fixture)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(commands.read_text().splitlines()[start:], events, result.stderr)
                progress = gpu_trial_records.read_json(root / 'progress.json')
                self.assertIn(error, result.stderr)
                if events[-1] == 'progress start failed':
                    self.assertEqual(progress['step'], 'start failed')
                    self.assertIn(error, str(progress['line']))
                    self.assertFalse((root / 'progress-sent').is_file())
                else:
                    self.assertEqual(progress['step'], 'runner start')
                    self.assertTrue((root / 'progress-sent').is_file())

    def test_hana_nextest_above_price_cap_refuses_before_launch(self) -> None:
        override_fixture_settings(conf.path('build_targets'), 'cap.hana-gpu.hana.gpu_tests=0.25')
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.26')}
        code, output, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
        self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT)
        self.assertEqual(output, '')
        self.assertIn('applied quota and price cap', errors)
        self.assertEqual(self.fake.launches, [])
        self.assertEqual(self.fake.objects, {})

    def test_hana_capacity_wait_shares_the_launch_deadline(self) -> None:
        size = 'g6.2xlarge'
        interval = conf.read('cloud_gate').whole('hana_gpu_capacity_retry_s')
        lifetime = conf.read('cloud_gate').whole('hana_gpu_lifetime_minutes') * 60
        cases = (
            (self.worker.gates.api.timeout_s, False, False),
            (49, False, False),
            (70, True, False),
            (lifetime - interval, False, True),
        )
        for remaining, upload_timeout, is_launch in cases:
            with self.subTest(remaining=remaining, upload_timeout=upload_timeout):
                started = self.fake.now
                delays: list[float] = []
                events = len(self.fake.events)
                self.fake.put_times_out = upload_timeout
                self.fake.live_prices[self.fake.region, size] = Decimal('1')

                def lower_price(seconds: float) -> None:
                    delays.append(seconds)
                    self.assertEqual(self.book.read_snapshot().gate_reservations, [])
                    self.assertEqual(self.fake.objects, {})
                    self.fake.live_prices[self.fake.region, size] = Decimal('.44')
                    self.fake.now = started + lifetime - remaining

                with mock.patch.object(self.worker.gates, 'pause', new=lower_price):
                    code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))

                self.assertEqual(delays, [interval])
                if not is_launch:
                    self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT, errors)
                    self.assertIn('applied quota and price cap', errors)
                    self.assertNotIn('TimeoutExpired', errors)
                    self.assertEqual(self.fake.objects, {})
                    self.assertEqual(self.fake.launches, [])
                    self.assertEqual(self.fake.events[events:].count('put-object'), int(upload_timeout))
                    continue
                self.assertEqual(code, 0, errors)
                booking, = self.book.read_snapshot().gate_reservations
                trial_id = ledger.text(self.fake.manifest, 'trial')
                box = gpu_trial_records.gpu_box(aws_config.gpu_trial_root() / trial_id, trial_id, size, booking.attempt)
                self.assertEqual(ledger.instant(gpu_trial_records.read_json(box / 'request.json'), 'started'), int(started) + interval)
                self.assertEqual(booking.expires, int(started) + lifetime + trial.HANA_EXPIRY_MARGIN_SECONDS)
                first_launch = self.fake.events.index('run-instances:' + size)
                self.assertEqual(self.fake.events[events:first_launch].count('put-object'), 5)

    def test_hana_nextest_failure_and_invalid_results_terminate_the_box(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        self.fake.nextest_exit = 100
        for publish, valid, expected in ((True, True, 100), (False, True, trial.NEXTEST_INFRASTRUCTURE_EXIT),
                                        (True, False, trial.NEXTEST_INFRASTRUCTURE_EXIT)):
            with self.subTest(publish=publish, valid=valid):
                self.fake.lose_nextest_result = not publish
                self.fake.bad_nextest_identity = not valid
                code, output, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
                self.assertEqual(code, expected, errors)
                if publish and valid:
                    result = gpu_trial_records.mapping(cast(object, json.loads(output)))
                    self.assertEqual(result['exit_code'], 100)
                else:
                    self.assertEqual(output, '')
                    self.assertIn('without a result' if not publish else 'wrong attempt or source identity', errors)
                latest = self.fake.launches[-1]['ClientToken']
                settled, = [row for row in self.book.read_snapshot().gate_reservations if row.attempt == latest]
                self.assertIsInstance(settled.state, ledger.GateTerminated)

    def test_online_completion_keeps_results_and_removes_large_inputs(self) -> None:
        closure = self.folder / 'closure.export'
        closure.unlink()
        other = self.folder.with_name('another-trial')
        other.mkdir()
        roots = ('/nix/store/fixture',)
        with mock.patch.object(subprocess, 'run', side_effect=write_fixture_closure):
            checksum = trial.cache_closure_export(self.folder, 'nix-store', roots, {})
            self.assertEqual(trial.cache_closure_export(other, 'nix-store', roots, {}), checksum)
        trial.write_json(self.folder / 'closure.json', {'roots': list(roots)})
        hashes = gpu_trial_records.mapping(self.fake.manifest['sha256'])
        hashes['closure.json'] = trial.digest(self.folder / 'closure.json')
        self.assertEqual(hashes['closure.export'], checksum)
        trial.write_json(self.folder / 'manifest.json', self.fake.manifest)
        wait_file = self.folder / 'input-wait.json'
        trial.write_json(wait_file, {'action': 'upload', 'region': self.fake.region,
            'key': trial.gpu_shared_input_key('closure.export', checksum), 'since': int(self.fake.now),
            'pid': os.getpid(), 'start': 'earlier process'})
        self.execute()
        with self.assertRaises(FileNotFoundError):
            _ = gpu_trial_records.read_json(wait_file)
        self.assertEqual(gpu_trial_records.read_json(self.folder / 'online-result.json')['status'], 'complete')
        for name in trial.RUN_INPUT_NAMES:
            self.assertFalse((self.folder / name).exists())
        for size in self.fake.types:
            self.assertTrue((self.folder / 'machines' / size / '1/junit.xml').is_file())
            self.assertTrue((self.folder / 'boxes' / size / 'outcome.json').is_file())
        self.assertIn('GPU size trial', trial.compare(self.folder))
        self.assertEqual(trial.validate_prepared(self.folder).identity.trial_id, 'stable-fixture-trial')
        cached = self.folder.parent / gpu_trial_records.CLOSURE_CACHE / trial.closure_root_key(roots) / 'closure.export'
        self.assertTrue((other / 'closure.export').samefile(cached))
        self.assertEqual(cached.stat().st_nlink, 2)

    def test_invalid_online_folders_never_execute_or_remove_inputs(self) -> None:
        nested = aws_config.gpu_trial_root() / 'group/trial'
        nested.mkdir(parents=True)
        outside = self.root / 'outside-trial'
        outside.mkdir()
        alias = aws_config.gpu_trial_root() / 'alias'
        alias.symlink_to(self.folder, target_is_directory=True)
        for folder in (nested, outside):
            _ = (folder / 'closure.export').write_text('fixture input')
        for folder in (nested, outside, alias):
            with self.subTest(folder=folder):
                original = (folder / 'closure.export').read_bytes()
                with mock.patch.object(self.worker, 'run_trial') as run:
                    with self.assertRaisesRegex(ValueError, 'canonical direct child'):
                        self.worker.execute(folder, self.deployment)
                    run.assert_not_called()
                with mock.patch.object(trial, 'AwsCli') as api, redirect_stderr(StringIO()):
                    for mode in ('--worker', '--cleanup'):
                        self.assertEqual(trial.online_main([mode, str(folder), '--directory', str(self.state),
                                                           '--settings', str(self.settings)]), 1)
                    api.assert_not_called()
                service = mock.Mock(return_value=0)
                with self.assertRaisesRegex(ValueError, 'canonical direct child'):
                    _ = trial.start_service(folder, self.state, self.settings, service)
                service.assert_not_called()
                self.assertEqual((folder / 'closure.export').read_bytes(), original)
                for name in ('run-error.json', 'inputs-removed.json'):
                    self.assertFalse((folder / name).exists())
        self.assertEqual(self.fake.events, [])

    def test_online_failure_saves_the_error_before_removing_inputs(self) -> None:
        self.fake.fail_result = True
        with self.assertRaises(AwsUnavailable):
            self.execute()
        self.assertEqual(gpu_trial_records.read_json(self.folder / 'run-error.json')['status'], 'failed')
        self.assertTrue((self.folder / 'boxes' / self.fake.types[0] / 'launch.json').is_file())
        for name in trial.RUN_INPUT_NAMES:
            self.assertFalse((self.folder / name).exists())

    def test_assigned_runner_stops_preparation_before_it_removes_inputs(self) -> None:
        with self.assertRaisesRegex(ValueError, '32 hexadecimal digits'):
            trial.remove_unstarted_inputs(self.folder)
        cache = build_folders.build_folder_path(aws_config.gpu_trial_target('closure-cache'))
        self.assertTrue(cache.is_relative_to(self.root))
        cache.mkdir(parents=True)
        _ = (cache / 'closure.export').write_bytes(b'cached')
        with build_folders.leased_build_folder(aws_config.gpu_trial_target('trial-' + 'f' * 32)) as other:
            _ = (other / 'source.tar').write_bytes(b'other')

        write_stdlib_tool(self.root / 'systemd-run', r"""
import json, os, signal, sys
from pathlib import Path
root = Path(__file__).parent
folder = Path(os.environ['TRIAL_FOLDER'])
if '--cleanup' in sys.argv or '--remove-unstarted-inputs' in sys.argv:
    with (root / 'commands').open('a') as log:
        print(json.dumps(sys.argv[1:]), file=log)
    assert (folder / 'stop-requested').is_file()
    if '--cleanup' in sys.argv:
        sys.exit(0)
    assert Path(sys.argv[-1]) == folder
    if os.environ['CASE'] in ('worker', 'twice', 'preparing', 'worker-refused'):
        assert not (root / 'ended').exists()
    if os.environ['CASE'] == 'twice':
        os.kill(os.getppid(), signal.SIGHUP)
    sys.exit(int(os.environ['CASE'] in ('refused', 'absent-refused', 'worker-refused')))
if os.environ['CASE'] == 'recorded':
    (folder / 'stop-requested').touch()
if os.environ['CASE'] == 'online':
    (folder / 'online.json').write_text(json.dumps({'trial': folder.name}))
(root / 'service').touch()
os.kill(os.getppid(), signal.SIGTERM)
""")
        write_stdlib_tool(self.root / 'systemctl', r"""
import json, os, sys
from pathlib import Path
assert (Path(os.environ['TRIAL_FOLDER']) / 'stop-requested').is_file() == (os.environ['CASE'] != 'unwritable')
with Path(__file__).with_name('stops').open('a') as log:
    print(json.dumps(sys.argv[1:]), file=log)
sys.exit(5 if os.environ['CASE'] in ('absent', 'absent-refused', 'online') else 0)
""")
        write_stdlib_tool(self.root / 'prepare', """
import hashlib, json, os, signal, sys
from pathlib import Path
root, folder, inputs = map(Path, sys.argv[1:4])
source = inputs / 'source.tar'
source.write_bytes(b'fixture')
tree = inputs / 'read-only'
tree.mkdir()
(tree / 'entry').write_bytes(b'cargo')
tree.chmod(0o555)
def finish(*args):
    if source.exists() and (root / 'commands').exists() and (folder / 'stop-requested').is_file():
        (root / 'ended').touch()
    sys.exit(0)
signal.signal(signal.SIGTERM, finish)
signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
signal.alarm(30)
(root / 'started').touch()
if sys.argv[4] == 'preparing':
    (folder / 'manifest.json').write_text(json.dumps({
        'schema': 3, 'toolchain_source': 'nix', 'state': 'preparing', 'trial': folder.name}))
if sys.argv[4] in ('worker', 'twice', 'preparing', 'worker-refused'):
    os.kill(os.getppid(), signal.SIGTERM)
    signal.pause()
request = json.loads((folder / 'request.json').read_text())
(folder / 'manifest.json').write_text(json.dumps({
    'schema': 3, 'toolchain_source': 'nix', 'state': 'prepared', 'trial': folder.name,
    'commit': request['commit'], 'tree': 'b' * 40, 'hana_nextest': request['hana_nextest'],
    'sha256': {'source.tar': hashlib.sha256(source.read_bytes()).hexdigest()}}))
""")
        runner = """
import os, signal, sys
from pathlib import Path
from unittest.mock import patch
from uuid import UUID
from scripts.aws_target import gpu_size_trial as trial
from scripts.build_queue import queue_place as queue
from scripts.lint.memory_test_support import admission_configuration_fixture

root, folder, inputs = map(Path, sys.argv[1:4])
case, launch = sys.argv[4:6]
if case == 'unwritable':
    touch = Path.touch
    def refuse_request(path, *args, **kwargs):
        if path == folder / 'stop-requested':
            raise PermissionError('fixture write failure')
        return touch(path, *args, **kwargs)
    Path.touch = refuse_request
run = trial.subprocess.run
def check_timeout(argv, **kwargs):
    if argv[0] == 'systemctl' or '--remove-unstarted-inputs' in argv or '--cleanup' in argv:
        assert 0 < 2 * kwargs['timeout'] < trial.conf.read_or_repository('shutdown').whole('stop_grace_seconds')
    return run(argv, **kwargs)
trial.subprocess.run = check_timeout
def previous(*args):
    raise SystemExit(71)
signal.signal(signal.SIGTERM, previous)
def check():
    if case in ('before', 'refused'):
        signal.raise_signal(signal.SIGTERM)
setup = queue.PlaceSetup(root, root / 'scope', admission_configuration_fixture(), queue.ProgramPurpose.BATCH, (), None)
command = [str(root / 'prepare'), *sys.argv[1:]]
with (patch.object(trial, 'checked', return_value='a' * 40),
      patch.object(trial, 'export_source', return_value=root),
      patch.object(trial, 'preflight', return_value={}),
      patch.object(trial.gate.BuildHoldWait, 'wait_until_free'),
      patch.object(trial, 'preparation_place', return_value=setup.place(queue.UnreservedProgram())),
      patch.object(queue.QueuePlace, 'program_command', return_value=(root / 'started', command))):
    request = trial.HanaGpuRequest(('--test', 'shader_variants'), ('g6.2xlarge',))
    if launch == 'assigned':
        trial.run_nextest(root, 'a' * 40, request, launch=trial.AssignedHanaGpuLaunch(folder.name, check))
    else:
        with patch.object(trial, 'uuid4', return_value=UUID(hex=folder.name)), patch.object(trial, 'require_hana_gpu_setup'):
            trial.main(['archive', '--repo', str(root), '--commit', 'a' * 40, '--instance-types', 'c7a.4xlarge'])
"""
        cases = [('assigned', case) for case in ('worker', 'twice', 'worker-refused', 'before', 'refused', 'service')]
        cases.extend(('direct', case) for case in ('worker', 'twice', 'worker-refused', 'preparing', 'service',
                                                   'recorded', 'unwritable', 'online', 'absent', 'absent-refused'))
        for index, (launch, case) in enumerate(cases, 1):
            with self.subTest(launch=launch, case=case):
                folder = aws_config.gpu_trial_root() / f'{index:032x}'
                inputs = build_folders.build_folder_path(aws_config.gpu_trial_target('trial-' + folder.name))
                for marker in ('started', 'ended', 'service', 'commands', 'stops'):
                    (self.root / marker).unlink(missing_ok=True)
                result = subprocess.run([sys.executable, '-c', runner, str(self.root), str(folder), str(inputs), case, launch],
                    cwd=trial.ROOT, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=False,
                    env={**os.environ, 'BUILDLOG_SCOPE': '0', 'CASE': case, 'TRIAL_FOLDER': str(folder),
                         'PATH': str(self.root) + os.pathsep + os.environ['PATH']})
                self.assertEqual(result.returncode, 71 if launch == 'assigned' and case == 'service' else 143, result.stderr)
                if case == 'unwritable':
                    self.assertIn('fixture write failure', result.stderr)
                    self.assertFalse((folder / 'stop-requested').exists())
                else:
                    self.assertEqual((folder / 'stop-requested').is_file(), launch == 'direct' or case != 'service')
                if case in ('worker', 'twice', 'preparing', 'worker-refused'):
                    self.assertTrue((self.root / 'ended').exists())
                submitted = case in ('service', 'recorded', 'unwritable', 'online', 'absent', 'absent-refused')
                self.assertEqual((self.root / 'service').exists(), submitted)
                stops = self.root / 'stops'
                if launch == 'direct' and submitted:
                    stop, = stops.read_text().splitlines()
                    self.assertEqual(cast(list[str], json.loads(stop)), ['--user', '--no-block', 'stop',
                                                        trial.gpu_service_name(folder.name) + '.service'])
                else:
                    self.assertFalse(stops.exists())
                self.assertTrue((folder / 'prepare.log').is_file())
                commands = self.root / 'commands'
                if case in ('service', 'recorded', 'unwritable'):
                    self.assertFalse(commands.exists())
                    self.assertTrue(inputs.exists())
                    (inputs / 'read-only').chmod(0o755)
                    continue
                self.assertTrue(commands.is_file(), result.stderr)
                only, = commands.read_text().splitlines()
                args = cast(list[str], json.loads(only))
                if case == 'online':
                    self.assertIn('--no-block', args)
                    self.assertNotIn('--remove-unstarted-inputs', args)
                    cleanup = args[args.index('--cleanup'):]
                    self.assertEqual(cleanup[:3], ['--cleanup', str(folder), '--directory'])
                    cleanup[3] = str(self.state)
                    self.assertEqual(cleanup[4], '--settings')
                    cleanup[5] = str(self.settings)
                    self.assertTrue(inputs.exists())
                    with (mock.patch.object(trial, 'AwsCli', return_value=self.worker.gates.api),
                          mock.patch.object(trial.GpuTrialWorker, 'cleanup', side_effect=[False, True]) as confirm):
                        self.assertEqual(trial.online_main(cleanup), 1)
                        self.assertTrue(inputs.exists())
                        self.assertEqual(trial.online_main(cleanup), 0)
                        self.assertEqual(confirm.call_args_list, [mock.call(folder)] * 2)
                    self.assertFalse(inputs.exists())
                    continue
                self.assertEqual(args[:4], ['--user', '--collect', '--no-block', '--quiet'])
                self.assertIn('--working-directory=' + str(Path.home() / '.claude'), args)
                self.assertEqual(args[args.index('--') + 1:], [sys.executable, '-m', 'scripts.aws_target.gpu_size_trial',
                                                              '--remove-unstarted-inputs', str(folder)])
                removal = args[-2:]
                if case in ('absent', 'absent-refused'):
                    with (mock.patch.object(trial, 'gate_deployment', return_value=self.deployment),
                          mock.patch.object(cloud_gate, 'GateWorker', return_value=self.worker.gates),
                          mock.patch.object(trial.GpuTrialWorker, 'run_trial') as run, redirect_stderr(StringIO()) as errors):
                        self.assertEqual(trial.online_main(['--worker', str(folder), '--directory', str(self.state),
                                                            '--settings', str(self.settings)]), 1)
                        self.assertIn('requested a stop before the trial started', errors.getvalue())
                        run.assert_not_called()
                    self.assertNotIn('run-instances', self.fake.events)
                    self.assertFalse((folder / 'online.json').exists())
                if case == 'preparing':
                    with self.assertRaisesRegex(ValueError, 'no completed preparation'):
                        _ = trial.validate_prepared(folder)
                    manifest = gpu_trial_records.read_json(folder / 'manifest.json')
                    trial.write_json(folder / 'manifest.json', {**manifest, 'trial': 'f' * 32})
                    with self.assertRaisesRegex(ValueError, 'folder name differs'):
                        trial.remove_unstarted_inputs(folder)
                    self.assertTrue(inputs.exists())
                    trial.write_json(folder / 'manifest.json', manifest)
                if case in ('refused', 'absent-refused', 'worker-refused'):
                    self.assertIn('Removing inputs here', result.stderr)
                else:
                    self.assertEqual((inputs / 'read-only/entry').read_bytes(), b'cargo')
                    if case == 'before':
                        online = folder / 'online.json'
                        trial.write_json(online, {})
                        self.assertEqual(trial.main(removal), 0)
                        self.assertTrue(inputs.exists())
                        self.assertFalse((folder / 'inputs-removed.json').exists())
                        online.unlink()
                    if case == 'worker':
                        self.check_removal_waits(folder, inputs, removal)
                    else:
                        self.assertEqual(trial.main(removal), 0)
                self.assertFalse(inputs.exists())
                self.assertEqual((folder / 'inputs-removed.json').exists(), case in (
                    'before', 'refused', 'absent', 'absent-refused', 'preparing'))
                self.assertEqual((cache / 'closure.export').read_bytes(), b'cached')
                self.assertEqual((other / 'source.tar').read_bytes(), b'other')

        with self.subTest(case='stop after booking before launch'):
            _ = self.prepare_assigned_trial()
            self.fake.live_prices = {(self.fake.region, 'g6.2xlarge'): Decimal('.44')}
            sign = self.worker.signed_links

            def stop_before_launch(folder: Path, online: dict[str, object], request: dict[str, object]) -> dict[str, str]:
                links = sign(folder, online, request)
                (folder / 'stop-requested').touch()
                return links

            with (mock.patch.object(self.worker, 'signed_links', new=stop_before_launch),
                  self.assertRaises(trial.GpuTrialStopReached)):
                self.worker.execute(self.folder, self.deployment)
            self.assertTrue((self.folder / 'stop-requested').is_file())
            self.assertEqual(self.fake.launch_requests, [])
            booking, = self.book.read_snapshot().gate_reservations
            self.assertIsInstance(booking.state, ledger.GateAbsent)

    def check_removal_waits(self, folder: Path, inputs: Path, removal: list[str]) -> None:
        blocked = Event()
        flock = fcntl.flock

        def observe(descriptor: int, operation: int) -> None:
            if operation == fcntl.LOCK_EX and not blocked.is_set():
                try:
                    flock(descriptor, operation | fcntl.LOCK_NB)
                except BlockingIOError:
                    blocked.set()
            flock(descriptor, operation)

        with ThreadPoolExecutor(max_workers=1) as pool, mock.patch.object(fcntl, 'flock', observe):
            with trial.trial_lock(folder):
                pending = pool.submit(trial.main, removal)
                self.assertTrue(blocked.wait(TEST_HANG_GUARD_SECS))
                self.assertFalse(pending.done())
                self.assertTrue(inputs.exists())
            self.assertEqual(pending.result(timeout=TEST_HANG_GUARD_SECS), 0)

    def test_assigned_stop_during_upload_removes_only_its_own_inputs(self) -> None:
        with build_folders.leased_build_folder(aws_config.gpu_trial_target('trial-' + 'b' * 32)) as other:
            _ = (other / 'source.tar').write_bytes(b'other')
        cache = build_folders.build_folder_path(aws_config.gpu_trial_target('closure-cache'))
        cached = cache / trial.closure_root_key(('/nix/store/fixture-system',)) / 'closure.export'
        cached.parent.mkdir(parents=True)
        cached.hardlink_to(self.folder / 'closure.export')
        original = self.folder
        for launch, digit in (('assigned', 'a'), ('direct', 'c'), ('complete', 'd'), ('budget stop', 'e')):
            with self.subTest(launch=launch):
                self.folder = shutil.copytree(original, original.with_name(digit * 32))
                self.check_stop_during_upload(other, cached, launch)

    def check_stop_during_upload(self, other: Path, cached: Path, launch: str) -> None:
        claim = self.prepare_assigned_trial()
        self.fake.manifest['schema'] = 3
        trial.write_json(self.folder / 'manifest.json', self.fake.manifest)
        trial.write_json(self.folder / 'online.json', {'trial': claim, 'region': self.fake.region})
        spec = aws_config.gpu_trial_target('trial-' + claim)
        self.assertTrue(spec.parent.is_relative_to(self.root))
        with build_folders.leased_build_folder(spec) as inputs:
            for name in trial.RUN_INPUT_NAMES:
                if name != 'payload.tar':
                    _ = (self.folder / name).rename(inputs / name)
            (inputs / 'upload-fixture').mkdir()
            payload = inputs / 'payload.tar'
            _ = payload.write_bytes(b'partial upload')
            closure = inputs / 'closure.export'
            closure.unlink()
            closure.hardlink_to(cached)
        contents = cached.read_bytes()
        args = ['--cleanup', str(self.folder), '--directory', str(self.state), '--settings', str(self.settings)]
        if launch == 'assigned':
            args.append('--assigned')
        receipt = gpu_trial_records.cleanup_receipt(self.folder)
        removed = self.folder / 'inputs-removed.json'
        attempt = gpu_trial_records.gpu_attempt_id(claim, 'g6.2xlarge')
        if launch == 'direct':
            with (mock.patch.object(trial, 'AwsCli', return_value=self.worker.gates.api),
                  mock.patch.dict(os.environ, SERVICE_RESULT='success', EXIT_CODE='killed', EXIT_STATUS='TERM'),
                  redirect_stderr(StringIO()) as errors):
                self.assertEqual(trial.online_main(args), 1)
                self.assertIn('run input cleanup refused', errors.getvalue())
                self.assertTrue(inputs.exists())
                self.assertFalse(receipt.exists())
                self.assertFalse(removed.exists())
            payload.unlink()
            with mock.patch.object(trial, 'AwsCli', return_value=self.worker.gates.api):
                self.assertEqual(trial.online_main(args), 0)
            self.assertFalse(removed.exists())
            self.assertEqual(trial.validate_prepared(self.folder).identity.trial_id, claim)
            receipt.unlink()
            _ = payload.write_bytes(b'partial upload')
            (self.folder / 'stop-requested').touch()
        elif launch in ('complete', 'budget stop'):
            trial.write_json(self.folder / 'online-result.json', {'trial': claim, 'status': launch})
        instance = 'i-' + claim[:8]
        now = int(self.fake.now)
        with self.book.transaction() as evidence:
            evidence.gate_reservations.append(ledger.GateReservation(attempt, now, now + 600,
                Decimal('.18'), Decimal(0), region=self.fake.region, instance_type='g6.2xlarge',
                mode='gpu-size-trial', trial=ledger.GateTrialBudget(claim, Decimal(6))))
        with (mock.patch.object(trial, 'AwsCli', return_value=self.worker.gates.api),
              mock.patch.object(cloud_gate, 'GateWorker', return_value=self.worker.gates)):
            for case in ('unconfirmed', 'running', 'hardlink', 'link', 'directory', 'confirmed'):
                with self.subTest(case=case), redirect_stderr(StringIO()) as errors:
                    if case == 'running':
                        self.book.resolve_gate(attempt, ledger.GateRunning(instance))
                        self.fake.instances[instance] = 'running'
                        self.fake.unconfirmed = True
                    elif case == 'hardlink':
                        self.fake.unconfirmed = False
                        (inputs / 'upload-fixture/second-link').hardlink_to(payload)
                    elif case == 'link':
                        payload.unlink()
                        payload.symlink_to(cached)
                    elif case == 'directory':
                        payload.unlink()
                        payload.mkdir()
                    elif case == 'confirmed':
                        payload.rmdir()
                        _ = payload.write_bytes(b'partial upload')
                    start = len(self.fake.events)
                    status = trial.online_main(args)
                    if case == 'running':
                        self.assertIn('terminate-instances', self.fake.events[start:])
                        self.assertEqual(self.fake.instances[instance], 'running')
                        self.assertTrue(payload.is_file())
                    elif case == 'hardlink':
                        self.assertEqual(self.fake.instances[instance], 'terminated')
                    self.assertEqual(status, 0 if case == 'confirmed' else 1, errors.getvalue())
                    self.assertEqual(inputs.exists(), case != 'confirmed')
                    self.assertEqual(receipt.exists(), case == 'confirmed')
                    self.assertEqual(removed.exists(), case == 'confirmed')
                    self.assertEqual(cached.read_bytes(), contents)
                    self.assertEqual((other / 'source.tar').read_bytes(), b'other')
                    if case in ('link', 'directory', 'hardlink'):
                        self.assertIn('run input cleanup refused', errors.getvalue())
        self.assertEqual(gpu_trial_records.read_json(receipt), {'trial': claim})

    def test_stop_cleanup_saves_an_error_and_removes_interrupted_run_inputs(self) -> None:
        manifest = gpu_trial_records.read_json(self.folder / 'manifest.json')
        manifest['tree'] = 'b' * 40
        manifest['hana_nextest'] = {'arguments': ['--test', 'fixture'], 'instance_types': ['g6.2xlarge']}
        trial.write_json(self.folder / 'manifest.json', manifest)
        arguments = ['--cleanup', str(self.folder), '--directory', str(self.state), '--settings', str(self.settings)]
        inputs = [self.folder / name for name in trial.RUN_INPUT_NAMES if name != 'payload.tar']
        payload = self.folder / 'payload.tar'
        wait_file = self.folder / 'input-wait.json'
        source_key = trial.gpu_shared_input_key('source.tar', trial.digest(self.folder / 'source.tar'))
        wait_on_input = """
import sys
from pathlib import Path
from scripts.aws_target.ledger import CostLedger
state, folder, region, key, now = sys.argv[1:]
with CostLedger(Path(state)).gpu_input_uploads(region, key, trial=Path(folder).name, action='upload',
                                               clock=lambda: float(now), wait_file=Path(folder) / 'input-wait.json'):
    raise RuntimeError('The fixture lock was released')
"""
        with (self.subTest(case='SIGTERM during an input lock wait'),
              self.book.gpu_input_uploads(self.fake.region, source_key, trial='holder',
                                          action='upload', clock=self.fake.clock),
              subprocess.Popen([sys.executable, '-c', wait_on_input, str(self.state), str(self.folder),
                                self.fake.region, source_key, str(self.fake.now)], stderr=subprocess.PIPE) as waiter):
            try:
                assert waiter.stderr is not None
                self.assertTrue(select.select([waiter.stderr], [], [], TEST_HANG_GUARD_SECS)[0])
                identity = process_start.process_start(waiter.pid)
                assert isinstance(identity, process_start.Started), identity
                self.assertEqual(gpu_trial_records.read_json(wait_file), {'action': 'upload', 'region': self.fake.region,
                    'key': source_key, 'since': int(self.fake.now), 'pid': waiter.pid, 'start': identity.start})
                waiter.terminate()
                _, diagnostics = waiter.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(waiter.returncode, -signal.SIGTERM, diagnostics)
                self.assertEqual(gpu_trial_records.read_json(wait_file)['pid'], waiter.pid)
            finally:
                if waiter.returncode is None:
                    waiter.kill()
        with (mock.patch.object(trial, 'AwsCli', return_value=self.worker.gates.api),
              mock.patch.object(trial.GpuTrialWorker, 'cleanup', side_effect=[False, True, True]) as cleanup):
            self.assertEqual(trial.online_main(arguments), 1)
            with self.assertRaises(FileNotFoundError):
                _ = gpu_trial_records.read_json(wait_file)
            self.assertTrue(all(path.exists() for path in inputs))
            self.assertFalse((self.folder / 'inputs-removed.json').exists())
            self.assertFalse(gpu_trial_records.cleanup_receipt(self.folder).exists())
            payload.mkdir()
            with redirect_stderr(StringIO()) as errors:
                self.assertEqual(trial.online_main(arguments), 1)
            self.assertIn('run input cleanup refused:', errors.getvalue())
            self.assertTrue(all(path.exists() for path in inputs))
            self.assertFalse((self.folder / 'inputs-removed.json').exists())
            self.assertFalse(gpu_trial_records.cleanup_receipt(self.folder).exists())
            payload.rmdir()
            with self.subTest(case='the input wait record cannot be removed'):
                wait_file.mkdir()
                kept = wait_file / 'kept'
                _ = kept.write_text('fixture content')
                with redirect_stderr(StringIO()) as errors:
                    self.assertEqual(trial.online_main(arguments), 0)
                self.assertIn(f'Cannot remove the input wait record {wait_file}', errors.getvalue())
                self.assertEqual(kept.read_text(), 'fixture content')
        self.assertEqual(cleanup.call_args_list, [mock.call(self.folder)] * 3)
        self.assertIn('before it saved a final result', str(gpu_trial_records.read_json(self.folder / 'run-error.json')['reason']))
        for name in trial.RUN_INPUT_NAMES:
            self.assertFalse((self.folder / name).exists())
        self.assertTrue((self.folder / 'inputs-removed.json').is_file())
        self.assertEqual(gpu_trial_records.read_json(gpu_trial_records.cleanup_receipt(self.folder)), {'trial': self.folder.name})
        self.assertTrue((self.folder / 'manifest.json').is_file())

    def test_stop_cleanup_refuses_a_manifest_that_names_another_trial(self) -> None:
        trial.write_json(self.folder / 'online.json', {'trial': self.fake.manifest['trial']})
        other_trial = 'other-trial'
        size = self.fake.types[0]
        attempt = gpu_trial_records.gpu_attempt_id(other_trial, size)
        now = int(self.fake.now)
        booking = ledger.GateReservation(attempt, now, now + 600, Decimal('.2'), Decimal(0),
            instance_type=size, region=self.fake.region, mode='gpu-size-trial',
            trial=ledger.GateTrialBudget(other_trial, Decimal('6')))
        self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)
        self.book.resolve_gate(attempt, ledger.GateRunning('i-other-trial'))
        self.fake.instances['i-other-trial'] = 'running'
        trial.write_json(self.folder / 'manifest.json', {**self.fake.manifest, 'trial': other_trial})
        args = ['--cleanup', str(self.folder), '--directory', str(self.state), '--settings', str(self.settings)]

        with (mock.patch.object(cloud_gate, 'GateWorker', return_value=self.worker.gates),
              redirect_stderr(StringIO()) as errors):
            self.assertEqual(trial.online_main(args), 1)

        self.assertEqual(self.fake.events, [])
        self.assertIn('The trial folder name differs from the manifest', errors.getvalue())
        self.assertFalse((self.folder / 'run-error.json').exists())
        self.assertFalse(gpu_trial_records.cleanup_receipt(self.folder).exists())
        self.assertEqual(self.fake.instances['i-other-trial'], 'running')

    def test_stop_cleanup_checks_the_folder_even_without_a_saved_trial_record(self) -> None:
        wrong_folder = shutil.copytree(self.folder, self.folder.with_name('wrong-trial'))
        trial_id = ledger.text(self.fake.manifest, 'trial')
        size = self.fake.types[0]
        attempt = gpu_trial_records.gpu_attempt_id(trial_id, size)
        now = int(self.fake.now)
        booking = ledger.GateReservation(attempt, now, now + 600, Decimal('.2'), Decimal(0),
            instance_type=size, region=self.fake.region, mode='gpu-size-trial',
            trial=ledger.GateTrialBudget(trial_id, Decimal('6')))
        self.assertIsInstance(self.book.reserve_gate(self.settings, booking), ledger.GateReserved)
        instance = 'i-original-trial'
        self.book.resolve_gate(attempt, ledger.GateRunning(instance))
        self.fake.instances[instance] = 'running'
        args = ['--cleanup', str(wrong_folder), '--directory', str(self.state), '--settings', str(self.settings)]

        with (mock.patch.object(cloud_gate, 'GateWorker', return_value=self.worker.gates),
              redirect_stderr(StringIO()) as errors):
            status = trial.online_main(args)

        self.assertEqual(self.fake.events, [])
        self.assertEqual(status, 1)
        self.assertIn('The trial folder name differs from the manifest', errors.getvalue())
        self.assertEqual(self.fake.instances[instance], 'running')
        self.assertFalse((wrong_folder / 'run-error.json').exists())

    def test_standalone_run_refuses_a_manifest_that_names_another_folder(self) -> None:
        trial.write_json(self.folder / 'manifest.json', {**self.fake.manifest, 'trial': 'other-trial'})
        reason = 'The trial folder name differs from the manifest'

        with self.subTest(entry='service'):
            service = mock.Mock(return_value=0)
            with self.assertRaisesRegex(ValueError, reason):
                _ = trial.start_service(self.folder, self.state, self.settings, service)
            service.assert_not_called()

        with self.subTest(entry='worker'):
            args = ['--worker', str(self.folder), '--directory', str(self.state), '--settings', str(self.settings)]
            with (mock.patch.object(cloud_gate, 'GateWorker', return_value=self.worker.gates),
                  mock.patch.object(trial, 'gate_deployment', return_value=self.deployment),
                  mock.patch.object(trial.GpuTrialWorker, 'run_trial') as run_trial,
                  redirect_stderr(StringIO()) as errors):
                status = trial.online_main(args)
            run_trial.assert_not_called()
            self.assertEqual(status, 1)
            self.assertIn(reason, errors.getvalue())

        self.assertEqual(self.book.read_snapshot().gate_reservations, [])
        self.assertEqual(self.fake.events, [])

    def test_worker_keeps_a_payload_file_it_did_not_create(self) -> None:
        payload = self.folder / 'payload.tar'
        _ = payload.write_bytes(b'fixture pre-existing payload')
        with (redirect_stderr(StringIO()) as errors,
              self.assertRaisesRegex(ValueError, 'no ownership evidence for the payload file')):
            self.execute()
        self.assertEqual(payload.read_bytes(), b'fixture pre-existing payload')
        self.assertNotIn('put-object', self.fake.events)
        self.assertIn(f'kept for a manual removal list: {payload} (gpu_size_trial,', errors.getvalue())
        self.assertFalse((self.folder / 'inputs-removed.json').exists())

    def test_worker_and_stop_keep_inputs_when_the_saved_trial_id_differs(self) -> None:
        trial.write_json(self.folder / 'online.json', {'trial': 'different-trial'})
        inputs = [self.folder / name for name in trial.RUN_INPUT_NAMES if name != 'payload.tar']
        with (redirect_stderr(StringIO()) as worker_errors,
              self.assertRaisesRegex(ValueError, 'The saved trial ID differs from the manifest')):
            self.execute()
        with (mock.patch.object(trial, 'AwsCli', return_value=self.worker.gates.api),
              mock.patch.object(trial.GpuTrialWorker, 'cleanup', return_value=True) as cleanup,
              redirect_stderr(StringIO()) as stop_errors):
            self.assertEqual(trial.online_main(['--cleanup', str(self.folder), '--directory', str(self.state),
                                               '--settings', str(self.settings)]), 1)
        cleanup.assert_not_called()
        self.assertEqual(self.fake.events, [])
        for path in inputs:
            notice = f'kept for a manual removal list: {path} (gpu_size_trial, The saved trial ID differs from the manifest)'
            self.assertTrue(path.exists())
            self.assertIn(notice, worker_errors.getvalue().splitlines())
            self.assertIn(notice, stop_errors.getvalue().splitlines())
        self.assertFalse((self.folder / 'inputs-removal-authorized.json').exists())
        self.assertFalse((self.folder / 'inputs-removed.json').exists())
        self.assertFalse(gpu_trial_records.cleanup_receipt(self.folder).exists())

    def test_stop_terminates_a_booked_instance_when_the_saved_trial_record_is_malformed(self) -> None:
        self.fake.fail_result = True
        self.fake.unconfirmed = True
        with self.assertRaisesRegex(ValueError, 'termination remains unconfirmed'):
            self.execute()
        booking, = self.book.read_snapshot().gate_reservations
        self.assertIsInstance(booking.state, ledger.GateRunning)
        _ = (self.folder / 'online.json').write_text('malformed fixture')
        self.fake.unconfirmed = False
        inputs = [self.folder / name for name in trial.RUN_INPUT_NAMES if name != 'payload.tar']
        with (mock.patch.object(trial, 'AwsCli', return_value=self.worker.gates.api),
              redirect_stderr(StringIO()) as errors):
            self.assertEqual(trial.online_main(['--cleanup', str(self.folder), '--directory', str(self.state),
                                               '--settings', str(self.settings)]), 1)
        settled, = self.book.read_snapshot().gate_reservations
        self.assertEqual(settled.attempt, booking.attempt)
        self.assertIsInstance(settled.state, ledger.GateTerminated)
        self.assertEqual(set(self.fake.instances.values()), {'terminated'})
        for path in inputs:
            self.assertTrue(path.exists())
            self.assertIn(f'kept for a manual removal list: {path} (gpu_size_trial, Cannot read the saved trial record:',
                          errors.getvalue())
        self.assertFalse((self.folder / 'inputs-removed.json').exists())

    def test_stop_refuses_a_missing_input_without_matching_cleanup_authorization(self) -> None:
        identity = trial.validate_prepared(self.folder).identity.cleanup_authorization()
        authorization = self.folder / 'inputs-removal-authorized.json'
        linked = self.root / 'authorization'
        trial.write_json(linked, identity)
        missing = self.folder / trial.RUN_INPUT_NAMES[0]
        missing.unlink()
        inputs = [self.folder / name for name in trial.RUN_INPUT_NAMES[1:] if name != 'payload.tar']
        arguments = ['--cleanup', str(self.folder), '--directory', str(self.state), '--settings', str(self.settings)]
        for case in ('empty', 'linked', 'stale trial', 'stale manifest'):
            with self.subTest(case=case):
                if case == 'empty':
                    authorization.touch()
                elif case == 'linked':
                    authorization.symlink_to(linked)
                elif case == 'stale trial':
                    trial.write_json(authorization, {**identity, 'trial': 'different-trial'})
                else:
                    trial.write_json(authorization, {**identity, 'manifest_sha256': '0' * 64})
                with (mock.patch.object(trial, 'AwsCli', return_value=self.worker.gates.api),
                      mock.patch.object(trial.GpuTrialWorker, 'cleanup', return_value=True),
                      redirect_stderr(StringIO()) as errors):
                    self.assertEqual(trial.online_main(arguments), 1)
                self.assertIn(missing.name, errors.getvalue())
                self.assertTrue(all(path.exists() for path in inputs))
                self.assertFalse((self.folder / 'inputs-removed.json').exists())
                self.assertFalse(gpu_trial_records.cleanup_receipt(self.folder).exists())
                authorization.unlink()

    def test_worker_keeps_inputs_if_the_manifest_is_replaced_after_validation(self) -> None:
        path = self.folder / 'manifest.json'
        manifest = gpu_trial_records.read_json(path)
        replacement = self.folder / 'replacement-manifest.json'
        trial.write_json(replacement, {**manifest, 'state': 'fixture replacement'})
        inputs = [self.folder / name for name in trial.RUN_INPUT_NAMES if name != 'payload.tar']

        def replace_manifest(_folder: Path, _deployment: dict[str, object], _manifest: dict[str, object]) -> None:
            _ = replacement.replace(path)

        with (mock.patch.object(self.worker, 'run_trial', side_effect=replace_manifest),
              redirect_stderr(StringIO()) as output,
              self.assertRaisesRegex(ValueError, 'The validated manifest changed before input removal')):
            self.execute()
        self.assertEqual(gpu_trial_records.read_json(path)['trial'], manifest['trial'])
        for entry in inputs:
            self.assertTrue(entry.exists())
            self.assertIn(f'kept for a manual removal list: {entry} (gpu_size_trial,', output.getvalue())
        self.assertFalse((self.folder / 'inputs-removal-authorized.json').exists())
        self.assertFalse((self.folder / 'inputs-removed.json').exists())

    def test_stop_refuses_a_fifo_before_reading_any_bytes_from_it(self) -> None:
        closure = self.folder / 'closure.export'
        closure.unlink()
        os.mkfifo(closure)
        arguments = ['--cleanup', str(self.folder), '--directory', str(self.state), '--settings', str(self.settings)]
        with (mock.patch.object(trial, 'AwsCli', return_value=self.worker.gates.api),
              mock.patch.object(trial.GpuTrialWorker, 'cleanup', return_value=True),
              redirect_stderr(StringIO()) as errors):
            self.assertEqual(trial.online_main(arguments), 1)
        reason = f'{closure}: expected a regular file without links'
        for name in trial.RUN_INPUT_NAMES:
            path = self.folder / name
            if name != 'payload.tar':
                self.assertTrue(path.exists())
            self.assertIn(f'kept for a manual removal list: {path} (gpu_size_trial, {reason})', errors.getvalue())
        self.assertFalse((self.folder / 'inputs-removal-authorized.json').exists())
        self.assertFalse((self.folder / 'inputs-removed.json').exists())

    def test_stop_retries_after_the_second_input_removal_fails(self) -> None:
        identity = trial.validate_prepared(self.folder).identity
        first, second = (self.folder / name for name in trial.RUN_INPUT_NAMES[:2])
        authorized = self.folder / 'inputs-removal-authorized.json'
        completed = self.folder / 'inputs-removed.json'
        arguments = ['--cleanup', str(self.folder), '--directory', str(self.state), '--settings', str(self.settings)]
        remove_file = trial.remove_trial_file

        def fail_second(folder: Path, path: Path) -> None:
            self.assertTrue(authorized.is_file())
            self.assertFalse(completed.exists())
            if path == second:
                self.assertFalse(first.exists())
                raise OSError('fixture removal failed')
            remove_file(folder, path)

        with (mock.patch.object(trial, 'AwsCli', return_value=self.worker.gates.api),
              mock.patch.object(trial.GpuTrialWorker, 'cleanup', return_value=True)):
            with (mock.patch.object(trial, 'remove_trial_file', side_effect=fail_second),
                  redirect_stderr(StringIO()) as errors):
                self.assertEqual(trial.online_main(arguments), 1)
            self.assertIn('fixture removal failed', errors.getvalue())
            self.assertFalse(first.exists())
            self.assertTrue(second.is_file())
            self.assertEqual(gpu_trial_records.read_json(authorized), identity.cleanup_authorization())
            self.assertFalse(completed.exists())
            self.assertEqual(trial.online_main(arguments), 0)
        self.assertTrue(all(not (self.folder / name).exists() for name in trial.RUN_INPUT_NAMES))
        self.assertTrue(completed.is_file())
        self.assertFalse(authorized.exists())

    def test_upload_creation_keeps_an_existing_directory_or_link_at_the_payload_path(self) -> None:
        payload = self.folder / 'payload.tar'
        online: dict[str, object] = {'bucket': 'fixture-bucket', 'bucket_region': self.fake.region}
        payload.mkdir()
        kept = payload / 'artifact'
        _ = kept.write_bytes(b'fixture payload directory')
        destination = self.root / 'payload-destination'
        _ = destination.write_bytes(b'fixture payload destination')
        with mock.patch.object(self.worker, 'upload') as upload:
            with self.assertRaises(FileExistsError):
                self.worker.artifacts(self.folder, online)
            self.assertEqual(kept.read_bytes(), b'fixture payload directory')
            _ = payload.rename(self.folder / 'saved-payload')
            payload.symlink_to(destination)
            with self.assertRaises(FileExistsError):
                self.worker.artifacts(self.folder, online)
            upload.assert_not_called()
        self.assertEqual(payload.readlink(), destination)
        self.assertEqual(destination.read_bytes(), b'fixture payload destination')
        closure = self.folder / 'closure.json'
        trial.write_json(closure, {'roots': ['/nix/store/fixture-system'],
                                   'public_paths': ['/nix/store/' + 'a' * 32 + '-public']})
        with self.assertRaisesRegex(ValueError, r'closure\.json differs from its saved SHA-256'):
            self.worker.artifacts(self.folder, online)
        self.assertEqual(self.fake.put_keys, [])

    def test_worker_keeps_a_replacement_payload(self) -> None:
        payload = self.folder / 'payload.tar'
        moved = self.folder / 'moved-payload'

        def replace_payload(path: Path) -> None:
            if path.name != payload.name:
                return
            self.assertEqual(path, payload)
            _ = path.rename(moved)
            _ = path.write_bytes(b'fixture replacement file')
            raise AwsUnavailable('fixture upload failed')

        self.fake.on_put_path = replace_payload
        with (redirect_stderr(StringIO()) as output,
              self.assertRaisesRegex(ValueError, 'no ownership evidence for the payload file')):
            self.execute()
        self.assertEqual(payload.read_bytes(), b'fixture replacement file')
        self.assertTrue(moved.is_file())
        self.assertIn(f'kept for a manual removal list: {payload} (gpu_size_trial, payload changed)', output.getvalue())
        self.assertFalse((self.folder / 'inputs-removed.json').exists())

    def test_upload_failure_removes_the_payload_and_requires_new_preparation(self) -> None:
        cargo = self.root / 'cargo-home.tar'
        trial.archive_cargo_home(self.folder / 'cargo-home', cargo)
        cases = (('payload-put', 'put-object'), ('home-closure-put', 'put-object'),
                 ('regional-copy', 'create-multipart-upload'))
        for name, operation in cases:
            with self.subTest(case=name):
                folder = self.folder.with_name(name)
                _ = shutil.copytree(self.folder, folder)
                manifest_path = folder / 'manifest.json'
                trial.write_json(manifest_path, {**gpu_trial_records.read_json(manifest_path), 'trial': folder.name})
                if name != 'payload-put':
                    remote = conf.read('cloud_gate').words('spot_candidate_regions')[1]
                    self.fake.quotas = {remote: largest_gate_vcpus(self.fake.types)}
                    self.fake.allow_regional_buckets = True
                    home = trial.GpuTrialBucket('fixture-bucket', self.fake.region)
                    regional = self.worker.prepare_input_bucket(home, str(self.deployment['deployment_id']),
                                                                remote, trial=folder.name)
                    for path in (folder / 'source.tar', cargo):
                        key = trial.gpu_shared_input_key(path.name, trial.digest(path))
                        self.fake.regional_objects[regional.name][key] = path.read_bytes()
                closure = folder / 'closure.export'
                closure_key = trial.gpu_shared_input_key(closure.name, trial.digest(closure))
                available: dict[str, bytes] = {}
                if name == 'payload-put':
                    for path in (closure, folder / 'source.tar', cargo):
                        available[trial.gpu_shared_input_key(path.name, trial.digest(path))] = path.read_bytes()
                    self.fake.objects.update(available)
                if name == 'regional-copy':
                    self.fake.objects[closure_key] = closure.read_bytes()
                event_start = len(self.fake.events)
                refusal_start = len(self.fake.refused_upload_keys)
                self.fake.refused_upload = operation
                with (redirect_stdout(StringIO()),
                      self.assertRaisesRegex(AwsUnavailable, f'{operation}: AccessDenied')):
                    self.worker.execute(folder, self.deployment)
                uploads = {'put-object', 'cp', 'create-multipart-upload', 'upload-part-copy', 'complete-multipart-upload'}
                self.assertEqual([event for event in self.fake.events[event_start:] if event in uploads], [operation])
                refused_key = (trial.GPU_TRIAL_REQUEST_PREFIX + folder.name + '/payload.tar'
                               if name == 'payload-put' else closure_key)
                self.assertEqual(self.fake.refused_upload_keys[refusal_start:], [refused_key])
                for key in available:
                    del self.fake.objects[key]
                for input_name in trial.RUN_INPUT_NAMES:
                    self.assertFalse((folder / input_name).exists())
                self.fake.refused_upload = ''
                event_start = len(self.fake.events)
                with self.assertRaisesRegex(ValueError, 'inputs were removed before upload'):
                    self.worker.execute(folder, self.deployment)
                self.assertEqual(self.fake.events[event_start:], [])

    def test_older_worker_removal_requires_new_preparation(self) -> None:
        """Reject a trial after an older worker removes its prepared inputs."""
        with mock.patch.object(self.worker, 'upload', side_effect=AwsUnavailable('fixture upload failed')):
            with self.assertRaisesRegex(AwsUnavailable, 'fixture upload failed'):
                self.worker.run_trial(self.folder, self.deployment, gpu_trial_records.read_json(self.folder / 'manifest.json'))
        prepared = trial.validate_prepared(self.folder)
        trial.remove_run_inputs(self.folder, self.fake.clock(), prepared.identity)
        for name in trial.RUN_INPUT_NAMES:
            self.assertFalse((self.folder / name).exists())
        with self.assertRaisesRegex(ValueError, 'inputs were removed before upload'):
            _ = trial.validate_prepared(self.folder)

    def test_upload_failure_keeps_the_prepared_inputs_until_the_trial_ends(self) -> None:
        """Keep the regional retry rule for comparison records without an upload marker."""
        arguments = ['--cleanup', str(self.folder), '--directory', str(self.state), '--settings', str(self.settings)]
        artifacts = self.worker.artifacts

        def upload_without_marker(folder: Path, online: dict[str, object]) -> None:
            _ = online.pop('upload_started')
            trial.save_online_trial(folder / 'online.json', online)
            artifacts(folder, online)

        with self.subTest(case='shared input fails validation before upload'):
            closure = self.folder / 'closure.export'
            original = closure.read_bytes()
            prepared = trial.validate_prepared(self.folder)

            def changed_closure(folder: Path, online: dict[str, object]) -> None:
                _ = closure.write_bytes(b'changed closure')
                try:
                    artifacts(folder, online)
                finally:
                    _ = closure.write_bytes(original)

            with (mock.patch.object(self.worker, 'artifacts', new=changed_closure),
                  self.assertRaisesRegex(ValueError, 'closure.export differs from its saved SHA-256')):
                self.execute()
            self.assertEqual(self.fake.put_keys, [])
            self.assertIs(gpu_trial_records.read_json(self.folder / 'online.json')['upload_started'], False)
            self.assertEqual(trial.validate_prepared(self.folder).identity, prepared.identity)

        for resumable in (True, False):
            with self.subTest(resumable=resumable):
                self.fake.fail_put = resumable
                if resumable:
                    with (mock.patch.object(self.worker, 'artifacts', new=upload_without_marker),
                          self.assertRaisesRegex(AwsUnavailable, 'put-object: SlowDown')):
                        self.execute()
                else:
                    self.execute()
                    self.assertEqual(gpu_trial_records.read_json(self.folder / 'online-result.json')['status'], 'complete')
                with mock.patch.object(trial, 'AwsCli', return_value=self.worker.gates.api):
                    self.assertEqual(trial.online_main(arguments), 0)
                self.assertFalse((self.folder / 'payload.tar').exists())
                for name in trial.RUN_INPUT_NAMES:
                    if name != 'payload.tar':
                        self.assertEqual((self.folder / name).exists(), resumable, name)
                if resumable:
                    self.assertEqual(trial.validate_prepared(self.folder).identity.trial_id, self.folder.name)

    def test_old_preparation_requires_the_nix_toolchain_fix(self) -> None:
        inputs = [self.folder / name for name in trial.RUN_INPUT_NAMES if name != 'payload.tar']
        manifest = gpu_trial_records.read_json(self.folder / 'manifest.json')
        manifest['schema'] = 1
        _ = manifest.pop('toolchain_source')
        trial.write_json(self.folder / 'manifest.json', manifest)
        with self.assertRaisesRegex(ValueError, 'Prepare the trial again with the Nix toolchain'):
            self.execute()
        self.assertEqual(self.fake.events, [])
        self.assertTrue(all(path.exists() for path in inputs))
        self.assertFalse((self.folder / 'inputs-removed.json').exists())

    def test_no_region_granted_stops_before_upload_or_launch(self) -> None:
        self.fake.quotas.clear()
        with self.assertRaisesRegex(ValueError, 'No configured region has an applied G and VT Spot quota'):
            self.execute()
        self.assertEqual(self.fake.launches, [])
        self.assertNotIn('put-object', self.fake.events)
        regions = conf.read('cloud_gate').words('spot_candidate_regions')
        self.assertEqual(self.fake.events, ['get-service-quota:' + region for region in regions])

    def test_comparison_chooses_the_cheapest_region_for_each_type(self) -> None:
        home, remote, no_quota = conf.read('cloud_gate').words('spot_candidate_regions')
        first, second = self.fake.types
        self.fake.quotas = {home: 8, remote: 8, no_quota: 4}
        self.fake.live_prices = {(home, first): Decimal('1.01'), (remote, first): Decimal('0.20'),
                                 (home, second): Decimal('0.10'), (remote, second): Decimal('0.30'),
                                 (no_quota, first): Decimal('0.01')}
        self.execute()
        self.assertEqual([row[:2] for row in self.fake.launch_requests], [(remote, first), (home, second)])

    def assert_saved_download(self, folder: Path, booking: ledger.GateReservation, names: Sequence[str],
                              *, stored_bytes: int = 0) -> None:
        """The attempt request gives the Builds page the size of the inputs and the price of the booking."""
        sizes = ledger.mapping(gpu_trial_records.read_json(folder / 'online.json')['bundle_sizes'])
        box = gpu_trial_records.gpu_box(folder, folder.name, booking.instance_type, booking.attempt)
        transfer = booking.gpu_bundle_transfer
        price = transfer.usd if isinstance(transfer, ledger.GpuBundleTransfer) else Decimal(0)
        download = ledger.mapping(gpu_trial_records.read_json(box / 'request.json')['download'])
        self.assertEqual(download['size_bytes'], stored_bytes + sum(ledger.nonnegative_integer(sizes, name) for name in names))
        self.assertEqual(Decimal(ledger.text(download, 'usd')), price)

    def test_comparison_counts_the_archive_transfer_for_remote_bookings(self) -> None:
        home, remote, _ = conf.read('cloud_gate').words('spot_candidate_regions')
        first, second = self.fake.types
        self.fake.quotas = {home: 8, remote: 8}
        self.fake.live_prices = {(home, first): Decimal('.30'), (remote, first): Decimal('.20'),
                                 (home, second): Decimal('.10'), (remote, second): Decimal('.30')}
        override_fixture_settings(conf.path('cloud_gate'), '# range: 0..\ngpu_size_trial.transfer_usd_per_gb=0.02')
        self.execute()
        remote_booking, home_booking = self.book.read_snapshot().gate_reservations
        self.assertEqual((remote_booking.region, home_booking.region), (remote, home))
        online = gpu_trial_records.read_json(self.folder / 'online.json')
        sizes = ledger.mapping(online['bundle_sizes'])
        names = ('closure.export', 'payload.tar', 'source.tar', 'cargo-home.tar')
        archive = trial.GPU_TRIAL_REQUEST_PREFIX + self.folder.name + '/hana-tests.tar.zst'
        size_bytes = sum(ledger.nonnegative_integer(sizes, name) for name in names) + len(self.fake.objects[archive])
        self.assertEqual(remote_booking.gpu_bundle_transfer,
                         ledger.GpuBundleTransfer(size_bytes, Decimal(size_bytes) * Decimal('0.00000000002')))
        self.assertEqual(home_booking.gpu_bundle_transfer, ledger.NoGpuBundleTransfer())
        for booking in (remote_booking, home_booking):
            self.assert_saved_download(self.folder, booking, (*names, 'hana-tests.tar.zst'))

    def test_resumed_comparison_reads_the_missing_archive_size_from_s3(self) -> None:
        home, remote, _ = conf.read('cloud_gate').words('spot_candidate_regions')
        first, second = self.fake.types
        self.fake.quotas = {home: 8, remote: 8}
        self.fake.live_prices = {(home, first): Decimal('.3'), (remote, first): Decimal('.2'),
                                 (home, second): Decimal('.1'), (remote, second): Decimal('.3')}
        self.upload_before_comparison_resume()
        path = self.folder / 'online.json'
        online = gpu_trial_records.read_json(path)
        sizes = ledger.mapping(online['bundle_sizes'])
        archive_bytes = ledger.nonnegative_integer(sizes, 'hana-tests.tar.zst')
        _ = sizes.pop('hana-tests.tar.zst')
        total_bytes = sum(ledger.nonnegative_integer(sizes, name) for name in sizes) + archive_bytes
        trial.write_json(path, online)
        self.execute()
        remote_booking, home_booking = self.book.read_snapshot().gate_reservations
        assert isinstance(remote_booking.gpu_bundle_transfer, ledger.GpuBundleTransfer)
        self.assertEqual(remote_booking.gpu_bundle_transfer.size_bytes, total_bytes)
        remote_request, home_request = (gpu_trial_records.read_json(gpu_trial_records.gpu_box(
            self.folder, self.folder.name, booking.instance_type, booking.attempt) / 'request.json')
            for booking in (remote_booking, home_booking))
        self.assertEqual(ledger.mapping(remote_request['download'])['size_bytes'], total_bytes)
        self.assertNotIn('download', home_request)

    def test_comparison_skips_failed_quota_reads_and_never_reads_undeployed_regions(self) -> None:
        home, broken, undeployed = conf.read('cloud_gate').words('spot_candidate_regions')
        self.deployment['regions'] = list(ledger.rows(self.deployment, 'regions')[:2])
        self.fake.quotas = {home: 8}
        self.fake.quota_timeouts.update((broken, undeployed))
        self.execute()
        self.assertEqual([row[:2] for row in self.fake.launch_requests], [(home, size) for size in self.fake.types])
        self.assertIn((broken, GPU_SPOT_QUOTA), self.fake.quota_reads)
        self.assertNotIn((undeployed, GPU_SPOT_QUOTA), self.fake.quota_reads)

    def test_comparison_uses_small_region_only_for_the_type_that_fits(self) -> None:
        first, larger = 'g4dn.2xlarge', 'g6.4xlarge'
        override_fixture_settings(conf.path('cloud_gate'), 'test_machines=' + machine_entries((first, larger), 'gpu'))
        home, remote, _ = conf.read('cloud_gate').words('spot_candidate_regions')
        self.fake.quotas = {home: 16, remote: 8}
        self.fake.live_prices = {(home, first): Decimal('.3'), (remote, first): Decimal('.1'),
                                 (home, larger): Decimal('.4'), (remote, larger): Decimal('.1')}
        self.execute()
        self.assertEqual([row[:2] for row in self.fake.launch_requests], [(remote, first), (home, larger)])

    def test_hana_resume_retries_a_booking_without_a_launch_record(self) -> None:
        size = 'g6.2xlarge'
        home, remote, _ = conf.read('cloud_gate').words('spot_candidate_regions')
        self.fake.quotas = {home: 8, remote: 8}
        self.fake.live_prices = {(home, size): Decimal('.2'), (remote, size): Decimal('.3')}
        execute = self.worker.execute

        def resume(folder: Path, deployment: dict[str, object]) -> None:
            manifest = gpu_trial_records.read_json(folder / 'manifest.json')
            with (mock.patch.object(self.worker, 'signed_links', side_effect=KeyboardInterrupt),
                  mock.patch.object(self.worker, 'cleanup', return_value=True),
                  self.assertRaises(KeyboardInterrupt)):
                self.worker.run_trial(folder, deployment, manifest)
            first, = self.book.read_snapshot().gate_reservations
            box = gpu_trial_records.gpu_box(folder, folder.name, size, first.attempt)
            self.assertIsInstance(first.state, ledger.GateLaunchPending)
            self.assertTrue((box / 'request.json').is_file())
            self.assertFalse((box / 'launch.json').exists())
            self.assertEqual(self.fake.launch_requests, [])
            execute(folder, deployment)
            confirmed, launched = self.book.read_snapshot().gate_reservations
            self.assertIsInstance(confirmed.state, ledger.GateAbsent)
            self.assertIsInstance(launched.state, ledger.GateTerminated)
            self.assertEqual([row[:2] for row in self.fake.launch_requests], [(remote, size)])

        with mock.patch.object(self.worker, 'execute', new=resume):
            code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))
        self.assertEqual(code, 0, errors)

    def selection_fixture(self, types: str) -> tuple[tuple[str, ...], int]:
        override_fixture_settings(conf.path('cloud_gate'),
            'test_machines=' + machine_entries(types.split(), 'gpu') + '\n'
            + 'spot_candidate_regions=fixture-first fixture-second fixture-last')
        values = conf.read('cloud_gate')
        regions = values.words('spot_candidate_regions')
        self.deployment['regions'] = [{'region': region} for region in regions]
        return regions, largest_gate_vcpus(machines.listed('gpu', values))

    def test_small_types_accept_a_region_with_room_for_two_boxes(self) -> None:
        regions, needed = self.selection_fixture('g6.xlarge g4dn.xlarge')
        self.fake.quotas = {regions[0]: 2 * needed}
        self.assertEqual(self.worker.comparison_regions(self.deployment, trial.settings()), {regions[0]: 2 * needed})
        self.assertEqual(self.fake.events, ['get-service-quota:' + region for region in regions])

    def test_region_below_the_largest_type_still_fits_the_smaller_type(self) -> None:
        regions, needed = self.selection_fixture('g6.xlarge g6.8xlarge')
        smaller = largest_gate_vcpus((next(iter(trial.settings().spot_max_usd_per_hour)),))
        self.fake.quotas = {regions[0]: smaller, regions[1]: needed, regions[2]: needed * 2}
        self.assertEqual(self.worker.comparison_regions(self.deployment, trial.settings()), self.fake.quotas)
        self.assertEqual(self.fake.events, ['get-service-quota:' + region for region in regions])

    def test_region_selection_uses_captured_limits_after_configuration_changes(self) -> None:
        regions, needed = self.selection_fixture('g6.xlarge g6.8xlarge')
        limits = trial.settings()
        _, smaller = self.selection_fixture('g6.xlarge')
        self.assertLess(smaller, needed)
        self.fake.quotas = {regions[0]: smaller - 1, regions[1]: needed}
        self.assertEqual(self.worker.comparison_regions(self.deployment, limits), {regions[1]: needed})
        self.assertEqual(self.fake.events, ['get-service-quota:' + region for region in regions])

    def test_quota_refusal_names_the_requirement_and_every_applied_value(self) -> None:
        regions, needed = self.selection_fixture('g6.xlarge g4dn.xlarge')
        self.fake.quotas = {region: needed - index - 1 for index, region in enumerate(regions)}
        with self.assertRaises(ValueError) as refused:
            _ = self.worker.comparison_regions(self.deployment, trial.settings())
        message = str(refused.exception)
        self.assertIn(f'at least {needed} vCPUs', message)
        for region in regions:
            self.assertIn(f'{region}={self.fake.quotas[region]}', message)
        self.assertEqual(self.fake.events, ['get-service-quota:' + region for region in regions])
        self.assertEqual(self.fake.launches, [])

    def test_unknown_gpu_vcpu_count_refuses_before_aws_reads(self) -> None:
        limits = trial.settings()
        price = next(iter(limits.spot_max_usd_per_hour.values()))
        unknown = replace(limits, spot_max_usd_per_hour={'fixture.unknown': price})
        with self.assertRaisesRegex(ValueError, 'No vCPU count is available for configured GPU type: fixture.unknown'):
            _ = self.worker.comparison_regions(self.deployment, unknown)
        self.assertEqual(self.fake.events, [])

    def test_not_offered_type_is_reported_and_next_type_runs(self) -> None:
        first, second = self.fake.types
        self.fake.missing.add(first)
        self.execute()
        self.assertEqual([row['InstanceType'] for row in self.fake.launches], [second])
        self.assertEqual(gpu_trial_records.read_json(self.folder / 'boxes' / first / 'outcome.json')['status'], 'not offered')

    def test_price_above_max_is_reported_without_launch(self) -> None:
        cases = (('one eligible size', self.fake.types[:1], False),
                 ('no eligible size', self.fake.types, False),
                 ('completion receipt write fails', self.fake.types, True))
        for name, expensive, fail_receipt in cases:
            with self.subTest(case=name):
                folder = self.folder.with_name(name.replace(' ', '-'))
                _ = shutil.copytree(self.folder, folder)
                manifest_path = folder / 'manifest.json'
                manifest = gpu_trial_records.read_json(manifest_path)
                manifest['trial'] = folder.name
                trial.write_json(manifest_path, manifest)
                self.fake.expensive = set(expensive)
                launch_start = len(self.fake.launches)
                upload_start = len(self.fake.put_keys)
                receipt = folder / 'online-result.json'
                args = [str(folder), '--directory', str(self.state), '--settings', str(self.settings)]
                save = cloud_gate.save

                def save_trial(path: Path, row: dict[str, object]) -> None:
                    if fail_receipt and path == receipt:
                        raise OSError('fixture completion receipt write failed')
                    save(path, row)

                def start_worker(command: Sequence[str]) -> int:
                    self.assertIn('--worker', command)
                    self.assertIn(str(folder), command)
                    return 0

                with (mock.patch.object(cloud_gate, 'GateWorker', return_value=self.worker.gates),
                      mock.patch.object(trial, 'gate_deployment', return_value=self.deployment),
                      redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors):
                    with mock.patch.object(cloud_gate, 'save', new=save_trial):
                        self.assertEqual(trial.online_main(['--worker', *args]), int(fail_receipt), errors.getvalue())
                    events_before_resume = len(self.fake.events)
                    if fail_receipt:
                        self.assertIn('fixture completion receipt write failed', errors.getvalue())
                        # Model the authorized removal that an older worker made after this failure.
                        identity = trial.validate_prepared(folder).identity
                        trial.remove_run_inputs(folder, self.fake.clock(), identity)
                        self.assertEqual(trial.online_main(['--cleanup', *args]), 0, errors.getvalue())
                        outcome = folder / 'boxes' / self.fake.types[-1] / 'outcome.json'
                        saved_outcome = outcome.with_suffix('.saved')
                        _ = outcome.rename(saved_outcome)
                        with self.assertRaisesRegex(ValueError, 'inputs were removed before upload'):
                            _ = trial.start_service(folder, self.state, self.settings, start_worker)
                        _ = saved_outcome.rename(outcome)
                        self.assertEqual(trial.start_service(folder, self.state, self.settings, start_worker), 0)
                    if expensive == self.fake.types:
                        self.assertEqual(trial.online_main(['--worker', *args]), 0, errors.getvalue())
                        self.assertEqual(self.fake.events[events_before_resume:], [])
                        self.assertEqual(gpu_trial_records.read_json(receipt), {'trial': folder.name, 'status': 'complete'})
                self.assertEqual([row['InstanceType'] for row in self.fake.launches[launch_start:]],
                                 list(self.fake.types[len(expensive):]))
                for size in expensive:
                    self.assertEqual(gpu_trial_records.read_json(folder / 'boxes' / size / 'outcome.json')['status'],
                                     'price above max')
                if expensive == self.fake.types:
                    self.assertEqual(self.fake.put_keys[upload_start:], [])

    def test_comparison_uses_guest_boot_when_the_state_read_fails(self) -> None:
        starts: dict[str, int] = {}
        reads: dict[str, int] = {}
        ended_at: dict[str, int] = {}
        original_results = self.fake.results

        def configure_launch(_attempt: str) -> None:
            self.fake.launch_state = 'running' if self.fake.launches else 'pending'

        def publish_result(attempt: str, size: str) -> None:
            original_results(attempt, size)
            starts[attempt] = int(self.fake.clock())
            key = trial.GPU_TRIAL_ARTIFACT_PREFIX + attempt + '/finished.json'
            self.fake.objects[key] = json.dumps({
                'status': 'complete', 'setup': {'boot': starts[attempt] + 5}, 'finished': starts[attempt] + 30.5,
            }).encode()

        def read_state(_region: str, instance: str) -> None:
            self.assertEqual(self.fake.instances[instance], 'terminated')
            reads[instance] = reads.get(instance, 0) + 1
            if instance == 'i-fixture-1' and reads[instance] == 1:
                raise subprocess.TimeoutExpired('describe-instances', 1)
            self.fake.pause(25)
            ended_at[instance] = int(self.fake.clock())

        self.fake.on_launch = configure_launch
        self.fake.on_instance_read = read_state
        with (mock.patch.object(self.fake, 'results', side_effect=publish_result),
              redirect_stderr(StringIO()) as errors):
            self.execute()

        self.assertIn('describe-instances: GpuAwsTimeout', errors.getvalue())
        self.assertEqual(reads, {'i-fixture-1': 2, 'i-fixture-2': 1})
        rows = self.book.read_snapshot().gate_reservations
        self.assertEqual(len(rows), len(self.fake.types))
        day = datetime.fromtimestamp(min(starts.values()), UTC).replace(hour=0, minute=0, second=0)
        hours = run_cost.box_hours(self.book, day, day + timedelta(days=1), self.fake.region, 'm7a.4xlarge')
        for booking in rows:
            assert isinstance(booking.state, ledger.GateTerminated)
            instance = booking.state.instance_id
            box = self.folder / 'boxes' / booking.instance_type
            self.assertEqual(gpu_trial_records.read_json(box / 'result.json')['status'], 'complete')
            launch_at = starts[booking.attempt]
            self.assertEqual(booking.guest_boot_at, launch_at + 5)
            if instance == 'i-fixture-1':
                self.assertIsNone(booking.running_started_at)
            else:
                self.assertEqual(booking.running_started_at, launch_at + self.fake.launch_seconds)
            self.assertEqual(booking.termination_observed_at, ended_at[instance])
            # Both boxes count from the launch that starts their price. The guest boot only proves that the box ran.
            duration = ended_at[instance] - (launch_at + self.fake.launch_seconds)
            self.assertGreater(duration, 0)
            self.assertEqual(hours[booking.instance_type, booking.region, day.date().isoformat()], Decimal(duration) / 3600)

    def test_gpu_launch_records_the_team_that_starts_the_service(self) -> None:
        self.fake.manifest['unit'] = 'builds'
        trial.write_json(self.folder / 'manifest.json', self.fake.manifest)
        commands: list[list[str]] = []

        def service(command: Sequence[str]) -> int:
            commands.append(list(command))
            return 0

        with mock.patch.dict(os.environ, BUILDLOG_UNIT='tools'):
            self.assertEqual(trial.start_service(self.folder, self.state, self.settings, service), 0)
        command, = commands
        setting, = [arg for arg in command if arg.startswith('--setenv=BUILDLOG_UNIT=')]
        self.assertEqual(setting, '--setenv=BUILDLOG_UNIT=tools')
        with mock.patch.dict(os.environ, BUILDLOG_UNIT=setting.split('=', 2)[2]):
            self.execute()
        units = [row.get('unit') for row in self.book.launches() if row['result'] == 'launched']
        self.assertEqual(units, ['tools'] * len(self.fake.types))

    def test_results_and_resolution_precede_next_launch(self) -> None:
        override_fixture_settings(conf.path('cloud_gate'), 'gpu_size_trial_gp3_usd_per_gib_month_by_region='
                                  + json.dumps({self.fake.region: 0.12}))
        spot_prices = dict(zip(self.fake.types, ('0.240000', '0.350000'), strict=True))
        self.fake.live_prices = {(self.fake.region, size): Decimal(price) for size, price in spot_prices.items()}
        launch_times = (self.fake.clock() + 2.5, self.fake.clock() + 62.5)
        self.fake.described_launch_times = [datetime.fromtimestamp(at, UTC).isoformat() for at in launch_times]
        self.execute()
        self.assertEqual([row['InstanceType'] for row in self.fake.launches], list(self.fake.types))
        events = self.fake.events
        first, second = self.fake.types
        self.assertLess(events.index('get-object:result-2.tar.gz'), events.index('terminate-instances'))
        self.assertLess(events.index('describe-instances'), events.index('run-instances:' + second))
        rows = self.book.read_snapshot().gate_reservations
        self.assertTrue(all(isinstance(row.state, ledger.GateTerminated) for row in rows))
        self.assertTrue(all(row.mode == 'gpu-size-trial' for row in rows))
        self.assertEqual([f'{row.allowance_usd:.9f}' for row in rows], ['0.028886667'] * len(self.fake.types))
        for size, launched_at, booking in zip((first, second), launch_times, rows, strict=True):
            self.assertTrue((self.folder / 'machines' / size / '2/samples/test.json').exists())
            launch_record = gpu_trial_records.read_json(self.folder / 'boxes' / size / 'launch.json')
            self.assertEqual(launch_record['spot_price'], {'usd_per_hour': spot_prices[size],
                                                          'zone': self.fake.region + 'a'})
            assert isinstance(booking.state, ledger.GateTerminated)
            self.assertEqual((launch_record['instance'], launch_record['launched_at']),
                             (booking.state.instance_id, launched_at))
        for launch in self.fake.launches:
            bootstrap = ledger.text(launch, 'UserData')
            self.assertIn('switch-to-configuration', bootstrap)
            self.assertIn('reboot', bootstrap)
            self.assertNotIn('fixture-secret', bootstrap)
            self.assertNotIn('AWS_SHARED_CREDENTIALS_FILE', bootstrap)
            self.assertEqual(launch['ImageId'], 'ami-nixos')
            self.assertEqual(gpu_trial_records.mapping(gpu_trial_records.mapping(launch['InstanceMarketOptions'])['SpotOptions'])['MaxPrice'],
                             str(trial.settings().spot_max_usd_per_hour[str(launch['InstanceType'])]))
            self.assertEqual(gpu_trial_records.mapping(gpu_trial_records.mapping(cast(list[object], launch['BlockDeviceMappings'])[0])['Ebs'])['VolumeSize'],
                             conf.read('cloud_gate').whole('gpu_size_trial_root_gib'))

    def test_comparison_reuploads_inputs_that_expire_before_the_last_box_can_stop(self) -> None:
        cargo_archive = self.root / 'cargo-home.tar'
        trial.archive_cargo_home(self.folder / 'cargo-home', cargo_archive)
        expiry_at = int(self.fake.now) + trial.settings().lifetime_minutes * 60 + 1
        expiry = format_datetime(datetime.fromtimestamp(expiry_at, UTC), usegmt=True)
        keys: list[str] = []
        for path, prefix, suffix in ((self.folder / 'closure.export', 'closure', '.export'),
                                     (self.folder / 'source.tar', 'source', '.tar'),
                                     (cargo_archive, 'cargo-home', '.tar')):
            key = f'{trial.GPU_TRIAL_REQUEST_PREFIX}{prefix}/{trial.digest(path)}{suffix}'
            self.fake.objects[key] = path.read_bytes()
            self.fake.expirations[key] = f'expiry-date="{expiry}", rule-id="GateArtifacts"'
            keys.append(key)
        self.fake.launch_seconds = 600
        puts_at_launch: dict[str, list[str]] = {}

        def record_puts(attempt: str) -> None:
            puts_at_launch[attempt] = self.fake.put_keys.copy()

        self.fake.on_launch = record_puts
        self.execute()

        first_puts, last_puts = puts_at_launch.values()
        self.assertEqual([key for key in first_puts if key in keys], keys)
        self.assertEqual(first_puts, last_puts)
        first, last = self.fake.types
        self.assertLess(ledger.instant(gpu_trial_records.read_json(self.folder / 'boxes' / first / 'request.json'), 'stop_at'), expiry_at)
        self.assertGreater(ledger.instant(gpu_trial_records.read_json(self.folder / 'boxes' / last / 'request.json'), 'stop_at'), expiry_at)
        locks = self.state / 'gpu-size-trial' / 'uploads'
        self.assertEqual([str(path.relative_to(locks)) for path in locks.rglob('*.lock')], ['controller.lock'])

    def upload_before_comparison_resume(self) -> None:
        artifacts = self.worker.artifacts

        def interrupt_after_upload(folder: Path, online: dict[str, object]) -> None:
            artifacts(folder, online)
            raise KeyboardInterrupt('fixture stops after upload')

        with (mock.patch.object(self.worker, 'artifacts', new=interrupt_after_upload),
              self.assertRaises(KeyboardInterrupt)):
            self.worker.run_trial(self.folder, self.deployment, gpu_trial_records.read_json(self.folder / 'manifest.json'))

    def test_resumed_comparison_refuses_trial_inputs_that_expire_before_the_box_stops(self) -> None:
        closure_path = self.folder / 'closure.json'
        closure = gpu_trial_records.read_json(closure_path)
        public_path = '/nix/store/' + 'a' * 32 + '-public'
        closure['public_paths'] = [public_path]
        trial.write_json(closure_path, closure)
        manifest_path = self.folder / 'manifest.json'
        manifest = gpu_trial_records.read_json(manifest_path)
        hashes = gpu_trial_records.mapping(manifest['sha256'])
        hashes['closure.json'] = trial.digest(closure_path)
        trial.write_json(manifest_path, manifest)
        self.upload_before_comparison_resume()
        prefix = trial.GPU_TRIAL_REQUEST_PREFIX + self.folder.name + '/'
        expiry = format_datetime(datetime.fromtimestamp(self.fake.now + 60, UTC), usegmt=True)
        manifest = gpu_trial_records.read_json(self.folder / 'manifest.json')
        for name in ('payload.tar', 'manifest.json', 'hana-tests.tar.zst'):
            with self.subTest(name=name):
                self.fake.expirations[prefix + name] = f'expiry-date="{expiry}", rule-id="GateArtifacts"'
                with self.assertRaisesRegex(ValueError, re.escape(name) + ' expires before the box can stop'):
                    self.worker.run_trial(self.folder, self.deployment, manifest)
                self.assertEqual(self.book.read_snapshot().gate_reservations, [])
                self.assertEqual(self.fake.launches, [])
                del self.fake.expirations[prefix + name]

        payload_key = prefix + 'payload.tar'
        original_payload = self.fake.objects[payload_key]
        online_path = self.folder / 'online.json'
        original_online = gpu_trial_records.read_json(online_path)
        early_marker_guest = b"from pathlib import Path\nroot = Path('.')\n(root / 'progress-sent').touch()\n"
        unused_helper = b'\ndef _record_gpu_progress_sent(root):\n    pass\n'
        for case, guest in (('invalid Python', b'  pass\n'),
                            ('older valid guest', b'# Older GPU guest\n'),
                            ('early marker', early_marker_guest),
                            ('early marker with unused helper', early_marker_guest + unused_helper),
                            ('current guest with an extra newline', trial.guest_program().encode('utf-8') + b'\n')):
            with self.subTest(saved_guest=case), BytesIO() as stream:
                with (tarfile.open(fileobj=BytesIO(original_payload)) as saved,
                      tarfile.open(fileobj=stream, mode='w') as replacement):
                    for member in saved:
                        if member.name == 'guest.py':
                            trial.add_payload_member(replacement, member.name, guest)
                        else:
                            replacement.addfile(member, saved.extractfile(member))
                payload = stream.getvalue()
                self.fake.objects[payload_key] = payload
                trial.write_json(online_path, {**original_online, 'payload_sha256': hashlib.sha256(payload).hexdigest()})
                uploads = list(self.fake.put_keys)
                reason = 'GpuGuestCompileError: The saved GPU guest differs from the current guest. Prepare a new GPU trial.'
                with self.assertRaisesRegex(ValueError, re.escape(reason)):
                    self.worker.run_trial(self.folder, self.deployment, manifest)
                self.assertEqual(self.fake.put_keys, uploads)
                self.assertEqual(self.fake.launch_requests, [])
        self.fake.objects[payload_key] = original_payload
        trial.write_json(online_path, original_online)

        with self.subTest(name='old payload missing closure checksums'):
            old_key = prefix + 'payload.tar'
            old_upload = BytesIO()
            with (tarfile.open(fileobj=BytesIO(self.fake.objects[old_key])) as current,
                  tarfile.open(fileobj=old_upload, mode='w') as old):
                for member in current:
                    content = current.extractfile(member)
                    if member.name == 'manifest.json':
                        assert content is not None
                        uploaded = gpu_trial_records.mapping(cast(object, json.load(content)))
                        del gpu_trial_records.mapping(uploaded['sha256'])['closure.json']
                        data = json.dumps(uploaded).encode()
                        member.size = len(data)
                        content = BytesIO(data)
                    old.addfile(member, content)
            self.fake.objects[old_key] = old_upload.getvalue()
            del gpu_trial_records.mapping(manifest['sha256'])['closure.json']
            trial.write_json(manifest_path, manifest)
            online_path = self.folder / 'online.json'
            online = gpu_trial_records.read_json(online_path)
            online['types'] = [self.fake.types[0]]
            online['payload_sha256'] = hashlib.sha256(old_upload.getvalue()).hexdigest()
            del online['closure_json_sha256'], online['public_paths_sha256']
            trial.write_json(online_path, online)
            uploaded_at_launch: list[list[str]] = []
            upload_start = len(self.fake.put_keys)

            def record_uploads(_attempt: str) -> None:
                uploaded_at_launch.append(self.fake.put_keys[upload_start:])

            self.fake.on_launch = record_uploads
            self.execute()

            launch, = self.fake.launches
            replacement_key, replacement_manifest = self.fake.put_keys[upload_start:]
            self.assertEqual(uploaded_at_launch, [[replacement_key, replacement_manifest]])
            self.assertIn('/' + replacement_key + '?', ledger.text(launch, 'UserData'))
            self.assertEqual(self.fake.objects[old_key], old_upload.getvalue())
            confirmation = gpu_trial_records.mapping(gpu_trial_records.read_json(online_path)['confirmed_inputs'])
            objects = gpu_trial_records.mapping(confirmation['objects'])
            self.assertNotIn(old_key, objects)
            self.assertNotIn(prefix + 'manifest.json', objects)
            for key in (replacement_key, replacement_manifest):
                self.assertEqual(objects[key], hashlib.sha256(self.fake.objects[key]).hexdigest())
            with tarfile.open(fileobj=BytesIO(self.fake.objects[replacement_key])) as payload:
                saved_closure = payload.extractfile('closure.json')
                saved_manifest = payload.extractfile('manifest.json')
                saved_paths = payload.extractfile('public-paths')
                assert saved_closure is not None and saved_manifest is not None and saved_paths is not None
                checksum = hashlib.sha256(saved_closure.read()).hexdigest()
                manifest_bytes = saved_manifest.read()
                self.assertEqual(self.fake.objects[replacement_manifest], manifest_bytes)
                record = gpu_trial_records.mapping(cast(object, json.loads(manifest_bytes)))
                self.assertEqual(gpu_trial_records.mapping(record['sha256'])['closure.json'], checksum)
                self.assertEqual(saved_paths.read(), (public_path + '\n').encode())
                self.assertIn('check_input closure.json ' + checksum, ledger.text(launch, 'UserData'))

    def test_comparison_booking_uses_the_time_after_a_slow_refresh(self) -> None:
        self.upload_before_comparison_resume()
        self.fake.now += 2 * 3600
        source = self.folder / 'source.tar'
        source_key = trial.gpu_shared_input_key(source.name, trial.digest(source))
        del self.fake.objects[source_key]
        ready_times: list[int] = []
        bookings: list[ledger.GateReservation] = []

        def upload_time(key: str) -> None:
            if key == source_key:
                self.fake.now += 20 * 60
                ready_times.append(int(self.fake.now))

        def capture_booking(attempt: str) -> None:
            bookings.append(next(row for row in self.book.read_snapshot().gate_reservations if row.attempt == attempt))

        self.fake.on_put = upload_time
        self.fake.on_launch = capture_booking
        self.execute()

        ready, = ready_times
        first, *_ = bookings
        self.assertEqual(first.at, ready)
        self.assertEqual(first.expires - first.at, trial.settings().lifetime_minutes * 60)
        request = gpu_trial_records.read_json(self.folder / 'boxes' / first.instance_type / 'request.json')
        self.assertEqual(ledger.instant(request, 'stop_at'), first.expires - 300)

    def test_comparison_refresh_refuses_changed_bytes_before_upload(self) -> None:
        self.upload_before_comparison_resume()
        self.fake.now += 2 * 3600
        manifest = gpu_trial_records.read_json(self.folder / 'manifest.json')
        uploads = self.fake.put_keys.copy()
        names = ('source.tar', 'closure.export')
        keys = [trial.gpu_shared_input_key(name, trial.digest(self.folder / name)) for name in names]
        for key in keys:
            del self.fake.objects[key]
        for name in names:
            with self.subTest(name=name):
                path = self.folder / name
                original = path.read_bytes()
                _ = path.write_bytes(b'changed fixture input')
                try:
                    with self.assertRaisesRegex(ValueError, re.escape(name) + ' differs from its saved SHA-256'):
                        self.worker.run_trial(self.folder, self.deployment, manifest)
                    self.assertEqual(self.fake.put_keys, uploads)
                    self.assertTrue(self.fake.objects.keys().isdisjoint(keys))
                    self.assertEqual(self.book.read_snapshot().gate_reservations, [])
                finally:
                    _ = path.write_bytes(original)

    def test_comparison_reads_result_and_archives_once_more_at_the_deadline(self) -> None:
        size = self.fake.types[0]
        attempt = 'fixture-attempt'
        box = self.folder / 'boxes' / size
        box.mkdir(parents=True)
        deadline = int(self.fake.now) + 7
        request: dict[str, object] = {'attempt': attempt, 'instance_type': size, 'stop_at': deadline}

        def publish(seconds: float) -> None:
            self.fake.now += 4
            self.assertLess(self.fake.now, deadline)
            self.fake.results(attempt, size)
            self.fake.pause(seconds - 4)

        with mock.patch.object(self.worker.gates, 'pause', side_effect=publish) as pause:
            self.worker.collect(self.folder, box, request,
                                {'bucket': 'fixture-bucket', 'bucket_region': self.fake.region}, 10,
                                instance='i-fixture')

        self.assertEqual(gpu_trial_records.read_json(box / 'result.json')['status'], 'complete')
        pause.assert_called_once_with(7)
        self.assertEqual(self.fake.now, deadline)
        for name in ('finished.json', 'result-1.tar.gz', 'result-2.tar.gz'):
            self.assertEqual(self.fake.events.count('list-objects-v2:' + name), 2)
            self.assertEqual(self.fake.events.count('get-object:' + name), 1)
        self.assertTrue((self.folder / 'machines' / size / '2/samples/test.json').exists())

    def test_budget_counts_previous_open_reservation(self) -> None:
        artifacts = self.worker.artifacts
        def uploaded(folder: Path, online: dict[str, object]) -> None:
            artifacts(folder, online)
            raise ValueError('fixture stops after upload')
        with mock.patch.object(self.worker, 'artifacts', side_effect=uploaded):
            with self.assertRaisesRegex(ValueError, 'fixture stops after upload'):
                self.execute()
        limits = trial.settings()
        first = self.fake.types[0]
        settings = cloud_gate.settings()
        booked_seconds = limits.lifetime_minutes * 60
        extra = trial.gpu_box_extra_cost(settings, conf.read(self.settings), self.fake.region,
            root_gib=settings.whole('gpu_size_trial_root_gib'), booked_seconds=booked_seconds,
            poll_window_seconds=booked_seconds, poll_seconds=settings.whole('gpu_size_trial_result_poll_s'), keys_per_check=4)
        next_cost = limits.spot_max_usd_per_hour[first] * limits.lifetime_minutes / 60 + extra
        remaining = limits.limit_usd - next_cost / 2
        reservation = ledger.GateReservation('older-attempt', int(self.fake.now), int(self.fake.now) + 3600,
            remaining, Decimal(0), mode='gpu-size-trial', region=self.fake.region,
            trial=ledger.GateTrialBudget('stable-fixture-trial', limits.limit_usd))
        self.assertIsInstance(self.book.reserve_gate(self.settings, reservation), ledger.GateReserved)
        self.execute()
        self.assertEqual(self.fake.launches, [])
        self.assertEqual(gpu_trial_records.read_json(self.folder / 'boxes' / first / 'outcome.json')['status'], 'budget stop')
        self.assertEqual(len(self.book.read_snapshot().gate_reservations), 1)
        self.execute()
        self.assertEqual(self.fake.launches, [])

    def test_comparison_launches_with_an_unrelated_open_booking_inside_budget(self) -> None:
        now = int(self.fake.now)
        reservation = ledger.GateReservation('unrelated', now, now + 600, Decimal('.2'), Decimal(0),
                                              region=self.fake.region, instance_type='m7a.4xlarge')
        self.assertIsInstance(self.book.reserve_gate(self.settings, reservation), ledger.GateReserved)
        self.execute()
        self.assertEqual([row['InstanceType'] for row in self.fake.launches], list(self.fake.types))
        earlier, *comparison = self.book.read_snapshot().gate_reservations
        self.assertTrue(ledger.gate_is_open(earlier))
        self.assertTrue(all(isinstance(row.state, ledger.GateTerminated) for row in comparison))

    def test_comparison_waits_for_another_gpu_trial_and_refuses_at_the_deadline(self) -> None:
        now = int(self.fake.clock())
        earlier = ledger.GateReservation('earlier-attempt', now, now + 600, Decimal('.2'), Decimal(0),
            region=self.fake.region, instance_type='g4dn.2xlarge', mode='gpu-size-trial',
            trial=ledger.GateTrialBudget('earlier-hana-nextest', Decimal('6')))
        self.assertIsInstance(self.book.reserve_gate(self.settings, earlier), ledger.GateReserved)
        instance = 'i-earlier'
        self.book.resolve_gate(earlier.attempt, ledger.GateRunning(instance))
        self.fake.instances[instance] = 'shutting-down'

        blocked = shutil.copytree(self.folder, self.folder.with_name('blocked-comparison'))
        manifest_path = blocked / 'manifest.json'
        trial.write_json(manifest_path, {**gpu_trial_records.read_json(manifest_path), 'trial': blocked.name})
        notice = 'waits for the confirmed end of the last GPU machine'
        deadline = self.fake.clock() + trial.settings().lifetime_minutes * 60
        with (redirect_stdout(StringIO()) as output,
              self.assertRaisesRegex(ValueError, 'An earlier GPU trial booking remains open')):
            self.worker.execute(blocked, self.deployment)
        self.assertEqual(self.fake.clock(), deadline)
        self.assertFalse((blocked / 'boxes').exists())
        self.assertEqual(output.getvalue().splitlines().count(notice), 1)
        self.assertEqual(self.fake.launch_requests, [])
        self.assertNotIn('terminate-instances', self.fake.events)
        saved, = self.book.read_snapshot().gate_reservations
        self.assertEqual(saved.state, ledger.GateRunning(instance))

        def close_during_wait(seconds: float) -> None:
            self.assertEqual(self.fake.launch_requests, [])
            self.fake.pause(seconds)
            self.fake.instances[instance] = 'terminated'
            self.book.resolve_gate(earlier.attempt, ledger.GateTerminated(int(self.fake.clock()), instance))

        with (mock.patch.object(self.worker.gates, 'pause', side_effect=close_during_wait) as pause,
              redirect_stdout(StringIO()) as output):
            self.worker.execute(self.folder, self.deployment)
        pause.assert_called_once_with(cloud_gate.settings().whole('gpu_size_trial_result_poll_s'))
        self.assertEqual(output.getvalue().splitlines().count(notice), 1)
        self.assertEqual([row['InstanceType'] for row in self.fake.launches], list(self.fake.types))

    def test_comparison_can_retry_after_a_pre_upload_booking_refusal(self) -> None:
        cases = (('earlier-booking', trial.EARLIER_GPU_BOOKING_OPEN),
                 ('price-read', 'describe-spot-price-history: InternalError'),
                 ('guest-write', 'fixture guest write failed'), ('payload-stat', 'fixture payload stat failed'))
        write_text = Path.write_text
        stat_path = Path.stat
        for name, reason in cases:
            with self.subTest(case=name):
                folder = self.folder.with_name(name)
                _ = shutil.copytree(self.folder, folder)
                manifest_path = folder / 'manifest.json'
                trial.write_json(manifest_path, {**gpu_trial_records.read_json(manifest_path), 'trial': folder.name})
                now = int(self.fake.clock())
                earlier = ledger.GateReservation('earlier-attempt', now, now + 600, Decimal('.2'), Decimal(0),
                    region=self.fake.region, instance_type=self.fake.types[0], mode='gpu-size-trial',
                    trial=ledger.GateTrialBudget('earlier-trial', Decimal('6')))
                if name == 'earlier-booking':
                    self.assertIsInstance(self.book.reserve_gate(self.settings, earlier), ledger.GateReserved)
                elif name == 'price-read':
                    self.fake.fail_price_read = True
                args = [str(folder), '--directory', str(self.state), '--settings', str(self.settings)]
                inputs = [folder / path for path in trial.RUN_INPUT_NAMES if path != 'payload.tar']
                event_start = len(self.fake.events)
                launch_start = len(self.fake.launches)

                def write_guest(path: Path, data: str, encoding: str | None = None, errors: str | None = None,
                                newline: str | None = None) -> int:
                    if name == 'guest-write' and path.name == 'guest.py' and path.parent.parent == folder:
                        raise OSError(reason)
                    return write_text(path, data, encoding=encoding, errors=errors, newline=newline)

                def stat_payload(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
                    if follow_symlinks and name == 'payload-stat' and path == folder / 'payload.tar':
                        raise OSError(reason)
                    return stat_path(path, follow_symlinks=follow_symlinks)

                with (mock.patch.object(cloud_gate, 'GateWorker', return_value=self.worker.gates),
                      mock.patch.object(trial, 'gate_deployment', return_value=self.deployment),
                      redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors):
                    with (mock.patch.object(Path, 'write_text', new=write_guest),
                          mock.patch.object(Path, 'stat', new=stat_payload)):
                        self.assertEqual(trial.online_main(['--worker', *args]), 1)
                    self.assertIn(reason, errors.getvalue())
                    self.assertEqual((folder / 'online.json').exists(), name != 'earlier-booking')
                    self.assertFalse((folder / 'inputs-removed.json').exists())
                    self.assertTrue(all(path.exists() for path in inputs))
                    _ = trial.validate_prepared(folder)
                    self.assertEqual(trial.online_main(['--cleanup', *args]), 0, errors.getvalue())
                    self.assertFalse((folder / 'inputs-removed.json').exists())
                    self.assertTrue(all(path.exists() for path in inputs))
                    _ = trial.validate_prepared(folder)
                    if name == 'earlier-booking':
                        self.assertEqual(self.fake.events[event_start:], [])
                        self.book.resolve_gate(earlier.attempt, ledger.GateAbsent(int(self.fake.clock())))
                    else:
                        uploads = {'put-object', 'cp', 'create-multipart-upload', 'upload-part-copy',
                                   'complete-multipart-upload'}
                        self.assertTrue(uploads.isdisjoint(self.fake.events[event_start:]))
                        self.fake.fail_price_read = False
                    self.assertEqual(self.fake.launches[launch_start:], [])
                    wait_file = folder / 'input-wait.json'
                    if name == 'price-read':
                        closure = folder / 'closure.export'
                        trial.write_json(wait_file, {'action': 'upload', 'region': self.fake.region,
                            'key': trial.gpu_shared_input_key(closure.name, trial.digest(closure)),
                            'since': int(self.fake.now), 'pid': os.getpid(), 'start': 'earlier process'})
                    self.assertEqual(trial.online_main(['--worker', *args]), 0, errors.getvalue())
                    if name == 'price-read':
                        with self.assertRaises(FileNotFoundError):
                            _ = gpu_trial_records.read_json(wait_file)

                self.assertEqual([row['InstanceType'] for row in self.fake.launches[launch_start:]],
                                 list(self.fake.types))
                self.assertTrue((folder / 'inputs-removed.json').is_file())

    def test_comparison_recovers_its_box_before_waiting_for_another_trial(self) -> None:
        self.fake.fail_result = True
        self.fake.unconfirmed = True
        with self.assertRaisesRegex(ValueError, 'termination remains unconfirmed'):
            self.execute()
        own, = self.book.read_snapshot().gate_reservations
        self.assertIsInstance(own.state, ledger.GateRunning)
        now = int(self.fake.clock())
        earlier = ledger.GateReservation('earlier-attempt', now, now + 600, Decimal('.2'), Decimal(0),
            region=self.fake.region, instance_type=self.fake.types[0], mode='gpu-size-trial',
            trial=ledger.GateTrialBudget('earlier-trial', Decimal('6')))
        self.assertIsInstance(self.book.reserve_gate(self.settings, earlier), ledger.GateReserved)
        self.fake.unconfirmed = False
        pause = self.worker.gates.pause
        waited: list[float] = []

        def settle_earlier(seconds: float) -> None:
            saved, other = self.book.read_snapshot().gate_reservations
            self.assertIsInstance(saved.state, ledger.GateTerminated)
            self.assertTrue(ledger.gate_is_open(other))
            self.assertEqual(len(self.fake.launches), 1)
            waited.append(seconds)
            pause(seconds)
            self.book.resolve_gate(earlier.attempt, ledger.GateAbsent(int(self.fake.clock())))

        with mock.patch.object(self.worker.gates, 'pause', new=settle_earlier):
            self.execute()

        self.assertEqual(waited, [cloud_gate.settings().whole('gpu_size_trial_result_poll_s')])
        self.assertEqual([row['InstanceType'] for row in self.fake.launches], list(self.fake.types))
        box = self.folder / 'boxes' / own.instance_type
        self.assertEqual(gpu_trial_records.read_json(box / 'outcome.json')['status'], 'incomplete')

    def test_hana_cancel_while_waiting_can_release_the_claim(self) -> None:
        self.folder = self.folder.rename(self.folder.with_name('a' * 32))
        claim = self.prepare_assigned_trial()
        paths = claim_state.state_paths('hana-gpu')
        owner = process_start.process_start(os.getpid())
        assert isinstance(owner, process_start.Started), owner
        paths.directory.mkdir(parents=True, exist_ok=True)
        record = {'claim_id': claim, 'episode': 'fixture-episode', 'attempt': 'fixture-attempt',
            'pid': os.getpid(), 'proc_start': owner.start, 'submitting_session': '', 'what': 'Hana GPU nextest',
            'worktree': str(self.root), 'since': datetime.now(UTC).isoformat(), 'remote_host': 'hana-gpu'}
        trial.write_json(paths.run, record)
        now = int(self.fake.clock())
        earlier = ledger.GateReservation('earlier-attempt', now, now + 600, Decimal('.2'), Decimal(0),
            region=self.fake.region, instance_type=self.fake.types[0], mode='gpu-size-trial',
            trial=ledger.GateTrialBudget('earlier-trial', Decimal('6')))
        self.assertIsInstance(self.book.reserve_gate(self.settings, earlier), ledger.GateReserved)
        lock = self.state / 'gpu-size-trial/controller.lock'
        lock.parent.mkdir(parents=True)

        def cancel(seconds: float) -> None:
            with exclusive(lock, wait=False) as status:
                self.assertIs(status, LockResult.ACQUIRED)
                self.assertEqual(trial.stop_assigned_gpu_service(claim), 0)
                with claim_state.locked(paths.lock):
                    self.assertEqual(claim_state.read_run(paths.run), record)
                    paths.run.unlink()
            self.fake.pause(seconds)
            self.book.resolve_gate(earlier.attempt, ledger.GateAbsent(int(self.fake.clock())))

        args = ['--worker', str(self.folder), '--directory', str(self.state), '--settings', str(self.settings), '--assigned']
        with (mock.patch.object(cloud_gate, 'GateWorker', return_value=self.worker.gates),
              mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stderr='')) as stop,
              mock.patch.object(trial, 'gate_deployment', return_value=self.deployment),
              mock.patch.object(self.worker.gates, 'pause', side_effect=cancel) as pause,
              redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors):
            self.assertEqual(trial.online_main(args), 1)
        self.assertIn('The Hana GPU service has no live claim', errors.getvalue())
        pause.assert_called_once()
        stop.assert_called_once_with(['systemctl', '--user', '--no-block', 'stop', trial.gpu_service_name(claim) + '.service'],
                                     stderr=subprocess.PIPE, text=True, check=False, env=mock.ANY)
        self.assertEqual(self.fake.events, [])
        self.assertEqual([row.attempt for row in self.book.read_snapshot().gate_reservations], [earlier.attempt])

    def test_hana_cancel_requests_a_stop_after_claim_release(self) -> None:
        claim = 'a' * 32
        paths = claim_state.state_paths('hana-gpu')
        self.assertFalse(paths.run.exists())
        with mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 7, stderr='')) as stop:
            self.assertEqual(trial.stop_assigned_gpu_service(claim), 7)
        stop.assert_called_once_with(['systemctl', '--user', '--no-block', 'stop', trial.gpu_service_name(claim) + '.service'],
                                     stderr=subprocess.PIPE, text=True, check=False, env=mock.ANY)

    def test_assigned_hana_caller_reports_the_saved_booking_refusal(self) -> None:
        _ = self.prepare_assigned_trial()
        request = trial.HanaGpuRequest(('--test', 'shader_variants'), ('g6.2xlarge',))
        now = int(self.fake.clock())
        earlier = ledger.GateReservation('earlier-attempt', now, now + 600, Decimal('.2'), Decimal(0),
            region=self.fake.region, instance_type=self.fake.types[0], mode='gpu-size-trial',
            trial=ledger.GateTrialBudget('earlier-trial', Decimal('6')))
        self.assertIsInstance(self.book.reserve_gate(self.settings, earlier), ledger.GateReserved)

        def prepare(_repo: Path, _commit: str, folder: Path, _request: trial.HanaGpuRequest, _fallback: ExitStack) -> None:
            _ = shutil.copytree(self.folder, folder, dirs_exist_ok=True)
            trial.write_json(folder / 'manifest.json', {**self.fake.manifest, 'trial': claim})

        def service(folder: Path, directory: Path, settings: Path, _execute: Callable[[Sequence[str]], int], *,
                    assigned: bool) -> int:
            self.assertTrue(assigned)
            args = ['--worker', str(folder), '--directory', str(directory), '--settings', str(settings), '--assigned']
            status = trial.online_main(args)
            self.assertEqual(status, 1)
            self.assertFalse(gpu_trial_records.cleanup_receipt(folder).exists())
            self.assertFalse(trial.assigned_gpu_cleanup_pending(claim))
            return status

        with (mock.patch.object(trial, 'prepare_locked', new=prepare),
              mock.patch.object(trial, 'start_service', new=service),
              mock.patch.object(trial, 'gate_deployment', return_value=self.deployment),
              mock.patch.object(cloud_gate, 'GateWorker', return_value=self.worker.gates),
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            for claim, failure in (('a' * 32, None), ('b' * 32, OSError('fixture removal failed'))):
                removal = (nullcontext() if failure is None else
                           mock.patch.object(trial, 'remove_unstarted_inputs', side_effect=failure))
                with self.subTest(claim=claim), removal:
                    launch = trial.AssignedHanaGpuLaunch(claim, lambda: None)
                    with self.assertRaises(ValueError) as refusal:
                        _ = trial.run_nextest(self.root, 'a' * 40, request, launch=launch)
                    self.assertEqual(str(refusal.exception), trial.EARLIER_GPU_BOOKING_OPEN)
                    self.assertIs(refusal.exception.__cause__, failure)
                    error = gpu_trial_records.read_json(aws_config.gpu_trial_root() / claim / 'run-error.json')
                    self.assertEqual(error['reason'], trial.EARLIER_GPU_BOOKING_OPEN)
                    self.assertEqual(self.fake.events, [])

    def test_gpu_booking_wait_allows_stop_cleanup_before_the_controller_lock(self) -> None:
        running = shutil.copytree(self.folder, self.folder.with_name('a' * 32))
        running_manifest = running / 'manifest.json'
        trial.write_json(running_manifest, {**gpu_trial_records.read_json(running_manifest), 'trial': running.name})
        earlier = shutil.copytree(self.folder, self.folder.with_name('earlier-gpu-trial'))
        manifest_path = earlier / 'manifest.json'
        trial.write_json(manifest_path, {**gpu_trial_records.read_json(manifest_path), 'trial': earlier.name})
        size = self.fake.types[0]
        attempt = gpu_trial_records.gpu_attempt_id(earlier.name, size)
        instance = 'i-earlier'
        now = int(self.fake.clock())
        reservation = ledger.GateReservation(attempt, now, now + 600, Decimal('.2'), Decimal(0),
            region=self.fake.region, instance_type=size, mode='gpu-size-trial',
            trial=ledger.GateTrialBudget(earlier.name, Decimal('6')))
        self.assertIsInstance(self.book.reserve_gate(self.settings, reservation), ledger.GateReserved)
        self.book.resolve_gate(attempt, ledger.GateRunning(instance))
        self.fake.instances[instance] = 'shutting-down'
        options = ['--directory', str(self.state), '--settings', str(self.settings)]
        lock = self.state / 'gpu-size-trial/controller.lock'
        lock.parent.mkdir(parents=True)

        def cleanup_during_wait(seconds: float) -> None:
            self.assertEqual(self.fake.launch_requests, [])
            waiting, = self.book.read_snapshot().gate_reservations
            self.assertEqual((waiting.attempt, waiting.state), (attempt, ledger.GateRunning(instance)))
            with exclusive(lock, wait=False) as status:
                self.assertIs(status, LockResult.ACQUIRED)
            self.fake.pause(seconds)
            self.book.record_inventory(ledger.ResourceInventory(int(self.fake.clock()), (), 'fixture', builder_removed=True))
            self.assertEqual(trial.online_main(['--cleanup', str(earlier), *options]), 0)

        def verify_launch_lock(_attempt: str) -> None:
            with exclusive(lock, wait=False) as status:
                self.assertIs(status, LockResult.BUSY)

        self.fake.on_launch = verify_launch_lock
        with (mock.patch.object(cloud_gate, 'GateWorker', return_value=self.worker.gates),
              mock.patch.object(trial, 'gate_deployment', return_value=self.deployment),
              mock.patch.object(self.worker.gates, 'pause', side_effect=cleanup_during_wait) as pause,
              redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors):
            self.assertEqual(trial.online_main(['--worker', str(running), *options]), 0, errors.getvalue())
        pause.assert_called_once_with(cloud_gate.settings().whole('gpu_size_trial_result_poll_s'))
        self.assertEqual([row['InstanceType'] for row in self.fake.launches], list(self.fake.types))
        settled, first, _ = self.book.read_snapshot().gate_reservations
        self.assertIsInstance(settled.state, ledger.GateTerminated)
        self.assertGreater(first.at, now)
        request = gpu_trial_records.read_json(running / 'boxes' / size / 'request.json')
        started = ledger.instant(request, 'started')
        self.assertGreater(started, now)
        self.assertEqual(ledger.instant(request, 'expires') - started, trial.settings().lifetime_minutes * 60)
        with mock.patch.object(target_config, 'ssh_target_state_directory', return_value=self.state):
            self.assertTrue(gpu_trial_records.assigned_gpu_cleanup_confirmed(running.name))

    def test_gpu_worker_refuses_a_booking_added_after_the_wait(self) -> None:
        def book_after_wait(trial_id: str, _deadline: float) -> None:
            self.assertFalse(self.worker.earlier_gpu_trial_open(trial_id))
            now = int(self.fake.clock())
            prior = ledger.GateReservation('earlier-attempt', now, now + 600, Decimal('.2'), Decimal(0),
                region=self.fake.region, instance_type=self.fake.types[0], mode='gpu-size-trial',
                trial=ledger.GateTrialBudget('other-trial', Decimal('6')))
            self.assertIsInstance(self.book.reserve_gate(self.settings, prior), ledger.GateReserved)

        with (mock.patch.object(self.worker, 'wait_for_earlier_gpu_trials', side_effect=book_after_wait) as wait,
              mock.patch.object(self.worker.gates, 'pause') as pause,
              self.assertRaisesRegex(ValueError, 'An earlier GPU trial booking remains open')):
            self.execute()
        wait.assert_called_once()
        pause.assert_not_called()
        self.assertFalse(self.fake.launch_requests)
        prior, = self.book.read_snapshot().gate_reservations
        self.assertEqual(prior.attempt, 'earlier-attempt')

    def test_comparison_tries_the_next_size_after_a_capacity_refusal(self) -> None:
        first, second = self.fake.types
        self.fake.launch_errors[self.fake.region, first] = (
            'An error occurred (InsufficientInstanceCapacity) when calling the RunInstances operation: fixture')
        self.execute()
        self.assertEqual([row['InstanceType'] for row in self.fake.launches], [second])
        refused, launched = self.book.read_snapshot().gate_reservations
        self.assertIsInstance(refused.state, ledger.GateAbsent)
        self.assertIsInstance(launched.state, ledger.GateTerminated)
        self.assertEqual(gpu_trial_records.read_json(self.folder / 'boxes' / first / 'outcome.json')['status'], 'refused')

    def test_resumed_comparison_skips_a_type_that_is_now_off(self) -> None:
        self.upload_before_comparison_resume()
        first, second = self.fake.types
        override_fixture_settings(conf.path('cloud_gate'), f'test_machines={first} gpu 8 off, {second} gpu 8')
        self.execute()
        self.assertEqual([row['InstanceType'] for row in self.fake.launches], [second])
        self.assertEqual(gpu_trial_records.read_json(self.folder / 'boxes' / first / 'outcome.json')['status'], 'off')

    def test_comparison_resumes_a_capacity_refusal_before_or_after_settlement(self) -> None:
        first, second = self.fake.types
        self.fake.launch_errors[self.fake.region, first] = (
            'An error occurred (InsufficientInstanceCapacity) when calling the RunInstances operation: fixture')
        box = self.folder / 'boxes' / first
        result_path, outcome_path = box / 'result.json', box / 'outcome.json'
        with (mock.patch.object(self.book, 'resolve_gate', side_effect=OSError('settlement interrupted')),
              mock.patch.object(self.worker, 'cleanup', return_value=True),
              self.assertRaisesRegex(OSError, 'settlement interrupted')):
            self.execute()

        result = gpu_trial_records.read_json(result_path)
        self.assertEqual(result['status'], 'refused')
        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateLaunchPending)
        save = cloud_gate.save

        def interrupt_outcome(path: Path, row: dict[str, object]) -> None:
            if path == outcome_path:
                raise OSError('outcome interrupted')
            save(path, row)

        with (mock.patch.object(cloud_gate, 'save', side_effect=interrupt_outcome),
              self.assertRaisesRegex(OSError, 'outcome interrupted')):
            self.execute()

        self.assertIsInstance(self.book.read_snapshot().gate_reservations[0].state, ledger.GateAbsent)
        self.assertFalse(outcome_path.exists())
        self.execute()
        self.assertEqual(gpu_trial_records.read_json(outcome_path), result)
        self.assertEqual([row['InstanceType'] for row in self.fake.launches], [second])
        self.assertEqual([event for event in self.fake.events if event.startswith('run-instances')],
                         ['run-instances', 'run-instances:' + second])

    def test_restart_reuses_trial_and_does_not_repeat_the_first_launch(self) -> None:
        with self.subTest(resume_from='first box ended'):
            self.fake.fail_result = True
            with self.assertRaises(AwsUnavailable):
                self.execute()
            first = self.book.read_snapshot().gate_reservations[0]
            self.assertIsInstance(first.state, ledger.GateTerminated)
            uploads = self.fake.events.count('put-object')
            self.execute()
            self.assertEqual([row['InstanceType'] for row in self.fake.launches], list(self.fake.types))
            self.assertEqual(self.fake.events.count('put-object'), uploads)
            rows = self.book.read_snapshot().gate_reservations
            self.assertEqual({row.trial.trial_id for row in rows if isinstance(row.trial, ledger.GateTrialBudget)},
                             {'stable-fixture-trial'})
            self.assertEqual(rows[0].attempt, first.attempt)

        with self.subTest(resume_from='all boxes ended and the old payload expired'):
            receipt = self.folder / 'online-result.json'
            receipt.unlink()
            manifest_path = self.folder / 'manifest.json'
            manifest = gpu_trial_records.read_json(manifest_path)
            del gpu_trial_records.mapping(manifest['sha256'])['closure.json']
            trial.write_json(manifest_path, manifest)
            online_path = self.folder / 'online.json'
            online = gpu_trial_records.read_json(online_path)
            del online['closure_json_sha256']
            trial.write_json(online_path, online)
            del self.fake.objects[trial.gpu_trial_input_key(online, 'payload.tar')]
            events_before_resume = len(self.fake.events)

            self.execute()

            self.assertEqual(gpu_trial_records.read_json(receipt), {'trial': self.folder.name, 'status': 'complete'})
            self.assertEqual(self.fake.events[events_before_resume:], [])

    def test_restart_cleans_the_booked_instance_without_local_launch_files(self) -> None:
        self.fake.fail_result = True
        self.fake.unconfirmed = True
        with self.assertRaisesRegex(ValueError, r'^get-object: AccessDenied\. GPU box termination remains unconfirmed;'
                                    + ' the next box cannot launch$'):
            self.execute()
        first = self.fake.types[0]
        box = self.folder / 'boxes' / first
        self.assertFalse((box / 'result.json').exists())
        (box / 'request.json').unlink()
        (box / 'launch.json').unlink()
        self.fake.unconfirmed = False
        self.execute()
        self.assertTrue(all(value == 'terminated' for value in self.fake.instances.values()))
        self.assertEqual(len(self.fake.launches), len(self.fake.types))

    def test_uncertain_termination_prevents_next_launch(self) -> None:
        self.fake.unconfirmed = True
        self.execute()
        self.assertEqual(len(self.fake.launches), 1)
        booking, = self.book.read_snapshot().gate_reservations
        first = self.folder / 'boxes' / booking.instance_type
        self.assertEqual(gpu_trial_records.read_json(first / 'outcome.json')['status'], 'complete')
        self.assertEqual(gpu_trial_records.read_json(self.folder / 'online-result.json')['status'], 'cleanup pending')
        self.assertIsInstance(booking.cleanup, ledger.GateCleanupPending)
        self.assertFalse((self.folder / 'inputs-removed.json').exists())
        self.execute()
        self.assertEqual(len(self.fake.launches), 1)
        self.fake.unconfirmed = False
        self.execute()
        self.assertEqual([row['InstanceType'] for row in self.fake.launches], list(self.fake.types))
        self.assertEqual(gpu_trial_records.read_json(self.folder / 'online-result.json')['status'], 'complete')

    def test_uncertain_termination_preserves_the_first_error(self) -> None:
        cleanup_error = 'GPU box termination remains unconfirmed; the next box cannot launch'
        cleanup_failure = 'Cannot read the fixture cleanup state'
        cleanup = self.worker.cleanup
        self.fake.unconfirmed = True
        cases = (
            ('result-read-failed', False),
            ('result-read-and-cleanup-failed', True),
        )
        for name, fail_cleanup in cases:
            with self.subTest(case=name):
                folder = self.folder.with_name(name)
                _ = shutil.copytree(self.folder, folder)
                manifest_path = folder / 'manifest.json'
                manifest = gpu_trial_records.read_json(manifest_path)
                manifest['trial'] = folder.name
                trial.write_json(manifest_path, manifest)
                launch_start = len(self.fake.launches)
                booking_start = len(self.book.read_snapshot().gate_reservations)
                self.fake.fail_result = True

                def finish_cleanup(path: Path) -> bool:
                    if fail_cleanup:
                        raise OSError(cleanup_failure)
                    return cleanup(path)

                with (redirect_stdout(StringIO()),
                      mock.patch.object(self.worker, 'cleanup', new=finish_cleanup),
                      self.assertRaisesRegex(ValueError, 'termination remains unconfirmed') as raised):
                    self.worker.execute(folder, self.deployment)

                text = str(raised.exception)
                first_error = 'get-object: AccessDenied'
                expected = (f'{first_error}. {cleanup_failure}. {cleanup_error}' if fail_cleanup
                            else f'{first_error}. {cleanup_error}')
                self.assertEqual(text, expected)
                self.assertIsInstance(raised.exception.__cause__, AwsUnavailable)
                self.assertEqual(str(raised.exception.__cause__), first_error)
                self.assertEqual(gpu_trial_records.read_json(folder / 'run-error.json')['reason'], text)
                self.assertEqual(len(self.fake.launches) - launch_start, 1)
                booking, = self.book.read_snapshot().gate_reservations[booking_start:]
                self.assertIsInstance(booking.state, ledger.GateRunning)
                self.assertFalse((folder / 'inputs-removed.json').exists())
                with mock.patch.object(self.fake, 'unconfirmed', False):
                    self.assertTrue(self.worker.cleanup(folder))

    def test_guest_program_is_standalone_and_has_no_aws_client(self) -> None:
        guest = trial.guest_program()
        _ = compile(guest, 'guest.py', 'exec')
        self.assertNotIn('scripts.aws_target', guest)
        self.assertNotIn('signal.signal', guest)
        self.assertIn('publish(run)', guest)

        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            path = Path(directory) / 'gpu_size_trial.py'
            original = Path(trial.__file__).read_text()
            _ = path.write_text(original)
            spec = spec_from_file_location('scripts.aws_target.fixture_gpu_size_trial', path)
            assert spec is not None and spec.loader is not None
            fixture = module_from_spec(spec)
            try:
                with mock.patch.dict(sys.modules, {spec.name: fixture}):
                    spec.loader.exec_module(fixture)
                    self.assertNotIn(str(path), linecache.cache)
                    stamp = path.stat()
                    _ = path.write_text('raise RuntimeError("The checkout changed")\n')
                    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
                    generate = cast(Callable[[], str], fixture.__dict__['guest_program'])
                    generated = generate()
                _ = compile(generated, 'guest.py', 'exec')
                self.assertEqual(generated, guest)
            finally:
                _ = linecache.cache.pop(str(path), None)

            _ = path.write_text(original)
            read_source = tokenize.open
            for filename, replacement in (
                    (path.name, ("self.partial_line = b''", "self.partial_line = b'changed'")),
                    ('process_group.py', ('if pid <= 1:', 'if pid <= 2:')),
                    (path.name, None)):
                with self.subTest(source=filename, unavailable=replacement is None):
                    def source_at_import(name: str) -> StringIO:
                        with read_source(name) as source:
                            contents = source.read()
                        if Path(name).name == filename:
                            if replacement is None:
                                raise FileNotFoundError(name)
                            previous, updated = replacement
                            contents = contents.replace(previous, updated, 1)
                        return StringIO(contents)

                    fixture = module_from_spec(spec)
                    with (mock.patch.dict(sys.modules, {spec.name: fixture}),
                          mock.patch.object(tokenize, 'open', new=source_at_import)):
                        spec.loader.exec_module(fixture)
                        generate = cast(Callable[[], str], fixture.__dict__['guest_program'])
                        with (mock.patch.object(trial, 'guest_program', new=generate),
                              self.assertRaisesRegex(ValueError, 'GpuGuestSourceMismatch: .*' + re.escape(filename))):
                            manifest = gpu_trial_records.read_json(self.folder / 'manifest.json')
                            self.worker.run_trial(self.folder, self.deployment, manifest)
                        self.assertEqual(self.fake.put_keys, [])
                        self.assertEqual(self.fake.launch_requests, [])

    def test_guest_compile_error_refuses_the_trial_before_upload(self) -> None:
        _ = self.prepare_assigned_trial()
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        arguments = ['--worker', str(self.folder), '--directory', str(self.state), '--settings', str(self.settings)]
        with (mock.patch.object(trial, 'GUEST', trial.GUEST + '\n  pass\n'),
              mock.patch.object(cloud_gate, 'GateWorker', return_value=self.worker.gates),
              mock.patch.object(trial, 'gate_deployment', return_value=self.deployment),
              redirect_stderr(StringIO()) as errors):
            self.assertEqual(trial.online_main(arguments), 1)
        self.assertIn('GpuGuestCompileError: The GPU guest program does not compile', errors.getvalue())
        self.assertEqual(self.fake.put_keys, [])
        self.assertEqual(self.fake.launch_requests, [])

    def prepare_assigned_trial(self) -> str:
        claim = self.folder.name
        self.fake.manifest['trial'] = claim
        self.fake.manifest['tree'] = 'b' * 40
        self.fake.manifest['hana_nextest'] = {
            'arguments': ['--test', 'shader_variants'], 'instance_types': ['g6.2xlarge']}
        self.fake.manifest['sha256'] = {name: checksum for name, checksum in
            gpu_trial_records.mapping(self.fake.manifest['sha256']).items() if name not in
            ('hana-tests.tar.zst', 'gpu_trial_wrapper.py', 'inventory.json')}
        trial.write_json(self.folder / 'manifest.json', self.fake.manifest)
        return claim

    def test_assigned_gpu_service_passes_an_absolute_state_root(self) -> None:
        _ = self.prepare_assigned_trial()
        cwd = self.root.resolve()
        execute = mock.Mock(return_value=0)
        with chdir(cwd), mock.patch.dict(os.environ, {'BUILD_TARGETS_STATE_DIR': 'target-state'}):
            self.assertEqual(trial.start_service(self.folder, self.state, self.settings, execute, assigned=True), 0)
        execute.assert_called_once()
        command = cast(list[str], execute.call_args.args[0])
        self.assertIn('--setenv=BUILD_TARGETS_STATE_DIR=' + str(cwd / 'target-state'), command)
        execute.reset_mock()
        with mock.patch.dict(os.environ):
            _ = os.environ.pop('BUILD_TARGETS_STATE_DIR', None)
            self.assertEqual(trial.start_service(self.folder, self.state, self.settings, execute, assigned=True), 0)
        execute.assert_called_once()
        command = cast(list[str], execute.call_args.args[0])
        self.assertEqual([arg for arg in command if arg.startswith('--setenv=BUILD_TARGETS_STATE_DIR=')], [])

    def test_cancel_stops_the_assigned_unit_and_terminates_the_box(self) -> None:
        claim = self.prepare_assigned_trial()
        commands: list[Sequence[str]] = []

        def launch(command: Sequence[str]) -> int:
            commands.append(command)
            self.assertIn('--unit=' + trial.gpu_service_name(claim), command)
            self.assertIn('--assigned', command)
            self.fake.unconfirmed = True
            self.fake.lose_nextest_result = True
            with self.assertRaisesRegex(ValueError, 'termination remains unconfirmed'):
                self.execute()
            self.assertIn('running', self.fake.instances.values())
            return 1

        self.assertEqual(trial.start_service(self.folder, self.state, self.settings, launch, assigned=True), 1)
        command, = commands
        cleanup, = [word.removeprefix('--property=ExecStopPost=') for word in command
                    if word.startswith('--property=ExecStopPost=')]

        def stop(arguments: Sequence[str], **_options: object) -> subprocess.CompletedProcess[str]:
            self.assertEqual(list(arguments), ['systemctl', '--user', 'stop', trial.gpu_service_name(claim) + '.service'])
            self.fake.unconfirmed = False
            return subprocess.CompletedProcess(arguments, trial.online_main(shlex.split(cleanup)[3:]), stderr='')

        with (mock.patch.object(trial, 'assigned_gpu_cleanup_pending', return_value=True),
                mock.patch.object(trial, 'AwsCli', return_value=self.worker.gates.api),
                mock.patch.object(subprocess, 'run', new=stop)):
            self.assertEqual(trial.stop_assigned_gpu_service(claim), 0)
        self.assertTrue(all(state == 'terminated' for state in self.fake.instances.values()))
        self.assertEqual(gpu_trial_records.read_json(gpu_trial_records.cleanup_receipt(self.folder)), {'trial': claim})

        cancel = shell_functions(trial.ROOT / 'scripts/direct/verify.sh',
                                 'remove_tool_folder', 'remove_tree_watch', 'stop_assigned_gpu_unit',
                                 'finish_hana_gpu_cost', 'cancel_tree_run', 'forward_mac_runner_signal')
        cancel += """
after_tree_change() { return 0; }
find_mac_runner_pid() { runner_pid=42; }
stop_tree_watch() { :; }
collect_child() { printf '%s %s\n' "$@"; }
verify_helper() { if [[ "$2" == stop-hana-gpu ]]; then printf '%s\n' "$*"; fi; }
note_event() { :; }
STEP_ASSIGNED_TARGET=hana-gpu
PLACEMENT_ASSIGNMENT_FILE=assignment.json
BUILD_TARGETS_SCRIPT=build_targets.py
TREE_WATCH_DIR=$1
TREE_CHANGED_STATUS=77
RUN_STARTED=0
CMD=test
"""
        for command, status in (('forward_mac_runner_signal TERM 143', 143), ('cancel_tree_run', 77)):
            with self.subTest(command=command):
                result = subprocess.run(['bash', '-c', cancel + command, 'verify.sh', str(self.root)],
                                        capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertNotIn('command not found', result.stderr)
                self.assertEqual(result.stdout.splitlines(),
                    ['42 TERM', 'build_targets.py stop-hana-gpu --assignment-file assignment.json'])

    def test_hana_worker_terminates_at_expiry_without_a_caller_stop(self) -> None:
        size = 'g6.2xlarge'
        self.fake.live_prices = {(self.fake.region, size): Decimal('.44')}
        self.fake.lose_nextest_result = True
        line = 'Compiling wgpu-core v27.0.1'
        cases = (
            ('last step', 40, f'last step: build start at 34 min after launch ({line})'),
            ('no progress', 10, 'the box sent no progress'),
            ('read fails', 40, 'the progress record could not be read (get-object: AccessDenied)'),
            ('malformed', 40, 'the progress record could not be read (Expected an object with text keys)'),
        )
        for name, lifetime, message in cases:
            with self.subTest(progress=name):
                boot_minutes = 11 if name == 'no progress' else 10
                override_fixture_settings(conf.path('cloud_gate'), f'hana_gpu_lifetime_minutes={lifetime}\n'
                    + f'gpu_size_trial.boot_report_minutes={boot_minutes}')
                self.fake.silent_nextest_box = name == 'no progress'
                self.fake.fail_progress_read = name == 'read fails'
                started = int(self.fake.now)
                launch_start = len(self.fake.launches)
                booking_start = len(self.book.read_snapshot().gate_reservations)

                def launched(attempt: str) -> None:
                    if name != 'no progress':
                        key = f'artifacts/gpu-size-trial/{attempt}/progress.json'
                        self.fake.objects[key] = b'[]' if name == 'malformed' else json.dumps({
                            'step': 'build start', 'at': started + 34 * 60, 'line': line,
                        }).encode()

                self.fake.on_launch = launched
                code, _, errors = self.nextest_cli((size,), ('--test', 'shader_variants'))

                self.assertEqual(code, trial.NEXTEST_INFRASTRUCTURE_EXIT)
                self.assertIn('reached its stop time without a result', errors)
                self.assertIn(message, errors)
                launch, = self.fake.launches[launch_start:]
                booking, = self.book.read_snapshot().gate_reservations[booking_start:]
                self.assertIsInstance(booking.state, ledger.GateTerminated)
                assert isinstance(booking.state, ledger.GateTerminated)
                deadline = started + lifetime * 60
                self.assertEqual(booking.state.at, deadline)
                self.assertEqual(booking.expires, deadline + 67 * 60)
                tags = ledger.rows(ledger.rows(launch, 'TagSpecifications')[0], 'Tags')
                self.assertIn({'Key': 'ExpiresAt', 'Value': str(deadline)}, tags)
                bootstrap = ledger.text(launch, 'UserData')
                self.assertIn(f'--on-calendar=@{deadline} ', bootstrap)
                self.assertEqual(set(self.fake.instances.values()), {'terminated'})

    def test_service_has_scaler_credentials_and_stop_cleanup(self) -> None:
        commands: list[list[str]] = []
        def execute(arguments: Sequence[str]) -> int:
            commands.append(list(arguments))
            with trial.held_trial(self.folder):
                with self.assertRaisesRegex(ValueError, 'held by a live run'):
                    with trial.new_trial(aws_config.gpu_trial_root() / 'next'):
                        self.fail('The service must hold its prepared folder')
            return 0
        credential = self.root / 'override-credentials'
        with mock.patch.dict(os.environ, {'AWS_SHARED_CREDENTIALS_FILE': str(credential)}):
            self.assertEqual(trial.start_service(self.folder, self.state, self.settings, execute), 0)
        command, = commands
        cleanup, = [value for value in command if value.startswith('--property=ExecStopPost=')]
        self.assertIn('--cleanup', cleanup)
        self.assertIn('scripts.aws_target.gpu_size_trial', cleanup)
        self.assertIn('--setenv=AWS_SHARED_CREDENTIALS_FILE=' + str(credential), command)


if __name__ == '__main__':
    _ = unittest.main()

"""Test the shared guest and the disposable resource definitions."""
from __future__ import annotations

from collections.abc import Callable
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import UTC, datetime
import fcntl
import gzip
from hashlib import sha256
import inspect
import json
import os
from pathlib import Path
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from types import SimpleNamespace
from typing import Self, TextIO, cast, override
import unittest
from unittest import mock

from scripts.aws_target import aws_trial, cloud_gate, cloud_gate_run, gate_box, gate_source, ledger, s3_presign
from scripts.aws_target import test_aws_trial as trial_tests
from scripts.aws_target.test_aws_trial import unpack_boot_script as unpack_boot_script
from scripts.aws_target.ledger_test_support import write_gate_config
from scripts.build_queue import queue_view
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib.process_group import open_descendant_pidfd
from scripts.lib.process_stat import process_fields
from scripts.lib.python_startup import sitecustomize as python_startup
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import gate
from scripts.test_times import gate_record, module_run


ROOT = Path(__file__).resolve().parents[2]
TRANSFER_MARKER = 'fixture-transfer-query-marker'


class GateBoxTests(unittest.TestCase):
    def test_module_path_limits_binary_settings_to_style_tests_with_a_pack(self) -> None:
        environment = {'PATH': '/tools'}
        links: dict[str, object] = {'style': 'fixture'}
        request: dict[str, object] = {'style_base_missing': True}
        root = Path('/box')
        style = Path('scripts/style/test_reader.py')
        other = Path('scripts/lib/test_reader.py')
        self.assertEqual(gate_box.module_path(root, links, request, environment, style, 'base'), environment)
        self.assertEqual(gate_box.module_path(root, {}, {}, environment, style), environment)
        self.assertEqual(gate_box.module_path(root, links, request, environment, other), {'PATH': '/box/style:/tools'})
        self.assertEqual(gate_box.module_path(root, links, {}, environment, other, 'base'), {'PATH': '/box/style:/tools'})
        self.assertEqual(gate_box.module_path(root, links, request, environment, style), {
            'PATH': '/box/style:/tools', 'STYLE_READER_BINARY': '/box/style/cargo-style',
            'STYLE_TEST_FINDING_BINARY': '/box/style/cargo-style'})
        links['style_base'] = 'base fixture'
        self.assertEqual(gate_box.module_path(root, links, {}, environment, style, 'base'), {
            'PATH': '/box/style_base:/tools', 'STYLE_READER_BINARY': '/box/style_base/cargo-style',
            'STYLE_TEST_FINDING_BINARY': '/box/style_base/cargo-style'})

    def test_redaction_handles_large_records_and_matches_across_blocks(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        secrets = root / 'transfer-secrets'
        log = root / 'gate.log'
        queries = [f'X-Amz-Signature={index:064x}&fixture=[+.*]'.encode() for index in range(7)]
        urls = [b'https://fixture.invalid/gate.log?' + query for query in queries]
        _ = secrets.write_bytes(b'\n'.join(url + b'#tail' for url in urls) + b'\n' + urls[0] + b'\n')
        row = b' '.join(url + b'#tail ' + query for url, query in zip(urls, queries, strict=True))
        prefix = b'x' * 65535
        _ = log.write_bytes(prefix + urls[0] + b'\n' + (row + b' ') * 6000 + b'\n' + queries[-1][:8])
        expected = (prefix + b'[URL removed]\n' + (b'[URL removed] [URL removed] ' * len(urls)) * 6000
                    + b'\n[URL removed]\n')
        result = subprocess.run(['perl', '-e', gate_box.GATE_RECORD_FILTER, str(secrets), str(log), '-'],
                                input=queries[-1][8:], stdout=subprocess.PIPE, check=True, timeout=3)
        self.assertEqual(sha256(result.stdout).digest(), sha256(expected).digest())

    def test_the_process_list_keeps_60_rows_and_the_filter_writes_its_whole_input(self) -> None:
        secrets = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'transfer-secrets'
        _ = secrets.write_text('')
        # The box ignores SIGPIPE, so a reader that stops early makes the filter report a write error.
        script = "trap '' PIPE; perl -e \"$1\" \"$2\" - | awk \"$3\""
        result = subprocess.run(['bash', '-c', script, 'log-push', gate_box.GATE_RECORD_FILTER, str(secrets),
                                 gate_box.PROCESS_LIST_AWK], input='process row\n' * 20000, capture_output=True,
                                text=True, check=True, timeout=10)
        self.assertEqual(result.stdout.splitlines(), ['process row'] * 60)
        self.assertEqual(result.stderr, '')

    def test_boot_carries_the_controller_source_and_guest_payload_identity(self) -> None:
        links = {"step": "size", "production": "1", "expires": "2000000000"}
        source = Path(self.enterContext(tempfile.TemporaryDirectory())) / "gate_box.py"
        for controller, guest in ((b"controller source", "first guest"), (b"edited controller", "first guest"),
                                  (b"edited controller", "second guest")):
            with self.subTest(guest=guest):
                _ = source.write_bytes(controller)
                with mock.patch.multiple(gate_box, __file__=str(source), GUEST=guest):
                    script = gate_box.user_data(links, "f" * 40, 20, 5, 1800)
                _, boot = unpack_boot_script(script)
                session = trial_tests.boot_session(boot)
                expected = shlex.quote(f"{sha256(controller).hexdigest()} {sha256(guest.encode()).hexdigest()}")
                self.assertIn(f"export GATE_CONTROLLER_INPUTS={expected}", session)

    def test_module_tool_profile_uses_the_boot_profile_order(self) -> None:
        script = gate_box.user_data({'step': 'size'}, 'f' * 40, 20, 5, 1800)
        _, boot = unpack_boot_script(script)
        session = trial_tests.boot_session(boot)
        self.assertIn('export GATE_NIX_TOOL_PROFILE="$system_profile $tool_folders $tool_outputs"', session)
        self.assertLess(session.index('export GATE_NIX_TOOL_PROFILE='), session.index('runuser -u gate-trial'))
        repo = ROOT
        profile = ("/nix/store/a-system", "/nix/store/c-tools/bin", "/nix/store/b-tools/bin",
                   "/nix/store/d-fonts")
        host = module_run.ModuleHostKind.AWS
        controller = module_run.ControllerInputs("a" * 64, "b" * 64)
        launcher = module_run.LauncherIdentity("scripts/lib/py", sha256((repo / "scripts/lib/py").read_bytes()).hexdigest())
        interpreter = Path(sys.executable).resolve()
        identity = module_run.LauncherIdentity(str(interpreter), sha256(interpreter.read_bytes()).hexdigest())
        expected = module_run.ModuleToolProfile(host, module_run.ModuleToolVersions("3.13", "2.51", "1.31", "22", "141"),
                                               profile, launcher, identity, controller)
        environment = {"GATE_CONTROLLER_INPUTS": " ".join(controller), "PATH": os.defpath}
        with (mock.patch.dict(os.environ, {**environment, "GATE_NIX_TOOL_PROFILE": "  ".join(profile)}, clear=True),
              mock.patch.object(subprocess, "run", side_effect=[
                  subprocess.CompletedProcess([], 0, f"{interpreter}\n3.13\n", ""),
                  *(subprocess.CompletedProcess([], 0, version, "") for version in expected.versions[1:]),
              ]) as probe):
            self.assertEqual(gate_box.aws_module_tool_profile(repo), expected)
            self.assertEqual(probe.call_count, 5)
        with (mock.patch.dict(os.environ, {**environment, "GATE_NIX_TOOL_PROFILE": "/nix/store/a-system /usr/bin"}),
              mock.patch.object(subprocess, "run") as probe):
            self.assertIs(gate_box.aws_module_tool_profile(repo), module_run.UnknownModuleInput.UNKNOWN)
            probe.assert_not_called()

    def test_paired_guest_uploads_warm_up_round_and_finish_stages_in_run_order(self) -> None:
        fixture = trial_tests.PairedTrialTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        check_transfers = '''import subprocess
run = subprocess.run

def check_transfer(args, *positional, **options):
    if args[0] == 'curl':
        body = ['--data-binary', '@-'] if options.get('stdin') is None else [
            '--header', 'Content-Type: application/x-www-form-urlencoded', '--upload-file', '/proc/self/fd/0']
        assert args == ['curl', '--disable', '--config', args[3], '--fail', '--silent',
                        '--write-out', '%{http_code}', '--max-time', '30',
                        '-X', 'PUT', *body, '-o', '/dev/null'], args
    return run(args, *positional, **options)

subprocess.run = check_transfer
'''
        with mock.patch.object(gate_box, 'GUEST', check_transfers + gate_box.GUEST):
            reply, _ = fixture.guest()
        self.assertNotIn('log_error', reply)
        log = (fixture.root / 'box/uploaded-log').read_text()
        lines = [line for line in log.splitlines() if ' stage=' in line]
        self.assertEqual([line.split(' stage=', 1)[1] for line in lines], [
            'source ready', 'warm-up base', 'warm-up changed', 'round 1 of 3 base', 'round 1 of 3 changed',
            'round 2 of 3 changed', 'round 2 of 3 base', 'round 3 of 3 base', 'round 3 of 3 changed', 'finish'])
        for line in lines:
            self.assertRegex(line, r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ stage=')
        runs = ledger.rows(reply, 'runs')
        self.assertEqual(len(runs), 6)
        self.assertTrue(all(set(row) == gate_box.RUN_FIELDS for row in runs))
        self.assertEqual(sum(line.startswith('{"module":') for line in log.splitlines()), 6)
        self.assertEqual(log.count('box_end cpu_ticks='), 1)
        self.assertEqual(log.count('box_end swap_total_kib='), 1)

    def test_paired_bootstrap_records_missing_end_counters_without_an_extra_put(self) -> None:
        fixture = trial_tests.PairedTrialTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        guest = gate_box.GUEST.replace('            entry(root, links, result)\n',
                                      '            candidate.log_box_end = lambda root: None\n            entry(root, links, result)\n')
        with mock.patch.object(gate_box, 'GUEST', guest):
            reply, _ = fixture.guest()
        self.assertEqual(reply['verdict'], 'pass', reply)
        self.assertNotIn('box_end cpu_ticks=', (fixture.root / 'box/uploaded-log').read_text())
        log = (fixture.root / 'box/boot.log').read_text()
        self.assertRegex(log, r'box_end cpu_ticks=user=.* steal=[0-9]+ supervisor=unavailable')
        self.assertEqual(log.count('box_end cpu_ticks='), 1)

    def test_paired_guest_refuses_a_link_or_a_different_git_root_before_reset(self) -> None:
        for commands, detail in (
            (("(root / 'base').rename(root / 'saved-base')",
              "(root / 'base').symlink_to(root / 'saved-base', target_is_directory=True)"), 'without links'),
            (("alias = root.parent / 'box-alias'",
              "alias.symlink_to(root, target_is_directory=True)", "root = alias"), 'without links'),
            (("(root / 'base/.git').rename(root / 'saved-git-file')",
              "subprocess.run(['git', 'init', '-q', str(root)], check=True)"), 'working tree root'),
        ):
            with self.subTest(commands=commands):
                fixture = trial_tests.PairedTrialTests()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                setup = "        (root / 'base/keep').write_text('fixture output')\n"
                setup += ''.join('        ' + command + '\n' for command in commands)
                stage = "        stage('source ready')"
                guest = gate_box.GUEST.replace(stage, setup + stage, 1)
                with mock.patch.object(gate_box, 'GUEST', guest):
                    reply, traces = fixture.guest()
                self.assertEqual(reply['verdict'], 'error')
                error = ledger.text(reply, 'error')
                self.assertIn('Cannot reset', error)
                self.assertIn(detail, error)
                self.assertEqual(traces, [])
                self.assertEqual((fixture.root / 'box/base/keep').read_text(), 'fixture output')

    def test_paired_log_put_removes_signed_urls_from_errors(self) -> None:
        fixture = trial_tests.PairedTrialTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        inject = '''
with (root / 'boot.log').open('a') as boot:
    os.dup2(boot.fileno(), 2)
run = subprocess.run
def fail_log_put(args, *positional, **options):
    if args[0] == 'curl':
        config = pathlib.Path(args[args.index('--config') + 1])
        if json.loads(config.read_text().partition('= ')[2]) == links['log']:
            return subprocess.CompletedProcess(args, 22, stdout=b'403')
    return run(args, *positional, **options)
subprocess.run = fail_log_put
'''
        load_links = "links = json.loads((root / 'links.json').read_text())\n"
        signed = 'https://fixture.invalid/gate.log?signature=' + TRANSFER_MARKER
        guest = gate_box.GUEST.replace(load_links, load_links + f"links['log'] = {signed!r}\n" + inject, 1)
        with mock.patch.object(gate_box, 'GUEST', guest):
            reply, _ = fixture.guest()
        box = fixture.root / 'box'
        for path in (box / 'uploaded-result', box / 'gate.log', box / 'boot.log'):
            self.assertFalse(TRANSFER_MARKER in path.read_text(), path.name)
        self.assertEqual(reply['verdict'], 'error')
        for field in ('error', 'log_error'):
            detail = ledger.text(reply, field)
            self.assertIn('PUT log failed (curl exit 22, HTTP 403)', detail)
            self.assertNotIn('CalledProcessError', detail)

    def test_paired_guest_stage_write_errors_keep_all_runs_and_pass_verdict(self) -> None:
        failure = '''class FailedStageWrite:
    def __enter__(self):
        return self
    def __exit__(self, *error):
        pass
    def write(self, text):
        (root / 'failed-stage-write').write_text(text)
        raise OSError('The stage write failed')

'''
        for name in ('warm-up base', 'finish'):
            with self.subTest(stage=name):
                fixture = trial_tests.PairedTrialTests()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                path = fixture.repo / 'scripts/aws_target/gate_box.py'
                source = path.read_text().replace('def stage(name):', failure + 'def stage(name):')
                source = source.replace("(root / 'boot.log').open('a')",
                    f"(FailedStageWrite() if name == {name!r} else (root / 'boot.log').open('a'))", 1)
                _ = path.write_text(source)
                _ = aws_trial.checked_git(fixture.repo, 'add', '.')
                _ = aws_trial.checked_git(fixture.repo, 'commit', '-qm', 'Fail the candidate stage writer')
                fixture.changed = aws_trial.checked_git(fixture.repo, 'rev-parse', 'HEAD')
                _ = aws_trial.checked_git(fixture.repo, 'push', str(fixture.origin), 'HEAD:refs/heads/stage')
                reply, traces = fixture.guest()
                self.assertEqual(reply['verdict'], 'pass', reply)
                self.assertIn(' stage=' + name + '\n', (fixture.root / 'box/failed-stage-write').read_text())
                self.assertEqual(len(traces), 8)
                runs = ledger.rows(reply, 'runs')
                self.assertEqual([(row['round'], row['variant']) for row in runs],
                                 [(1, 'base'), (1, 'changed'), (2, 'changed'), (2, 'base'), (3, 'base'), (3, 'changed')])
                self.assertTrue(all(row['status'] == 0 for row in runs))
                self.assertNotIn('error', reply)

    @override
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        write_gate_config(root / 'cloud_gate.conf')
        trial_tests.write_guest_config(root, slow_test_s=0.5)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {'CONF_DIR': str(root)})))

    def test_trial_and_route_share_one_guest(self) -> None:
        self.assertIs(aws_trial.GUEST, gate_box.GUEST)
        _ = compile(gate_box.GUEST, '<gate guest>', 'exec')
        self.assertNotIn('basedpyright', gate_box.GUEST)
        startup = repr(inspect.getsource(python_startup))
        self.assertIn(startup, gate_box.GUEST)
        self.assertIn('gate_runner.SelectedModules', gate_box.CANDIDATE_GUEST)
        self.assertIn("'HEAD^{tree}'", gate_box.GUEST)
        self.assertIn("'update-ref', 'refs/remotes/origin/main', gate_request['origin_main']", gate_box.GUEST)
        self.assertIn("'fetch', str(root / 'source.bundle'), links['commit']", gate_box.GUEST)

    def test_guest_names_no_gate_signal_function(self) -> None:
        for code in (gate_box.GUEST, gate_box.CANDIDATE_GUEST, gate_box.PAIRED_GUEST):
            self.assertNotIn('rollback_signals', code)
            self.assertNotRegex(code, r'\bgate_runner\.\w*signal\w*')
            self.assertNotIn('signal.signal', code)

    def test_boot_timestamps_use_local_kernel_and_cached_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _ = (root / 'links.json').write_text('{}')
            metadata = root / 'metadata.json'
            cloud_init = root / 'instance-data.json'
            stat = root / 'stat'
            _ = stat.write_text('cpu 1 2 3\nbtime 1768438700\n')
            prefix = gate_box.GUEST.split("links['boot'] =", 1)[0].replace(
                "'/proc/stat'", repr(str(stat))).replace(
                "'/etc/ec2-metadata/instance-identity-document'", repr(str(metadata))).replace(
                "'/run/cloud-init/instance-data.json'", repr(str(cloud_init)))
            document = {'pendingTime': '2026-01-15T01:00:00Z'}
            for cached in ('absent', 'identity', 'cloud-init', 'invalid'):
                with self.subTest(cached=cached), mock.patch.dict(os.environ,
                        {'GATE_BOX_DIR': str(root), 'GATE_USER_DATA_STARTED_AT': '1768438801'}):
                    metadata.unlink(missing_ok=True)
                    cloud_init.unlink(missing_ok=True)
                    if cached == 'identity':
                        _ = metadata.write_text(json.dumps(document))
                    elif cached == 'cloud-init':
                        _ = cloud_init.write_text(json.dumps({'ds': {'dynamic': {'instance-identity': {'document': document}}}}))
                    elif cached == 'invalid':
                        _ = metadata.write_text('{broken')
                    namespace: dict[str, object] = {}
                    exec(compile(prefix, '<boot timestamps>', 'exec'), namespace)
                    timestamps = ledger.mapping(namespace['timestamps'])
                    self.assertEqual(timestamps['kernel_boot_at'], 1768438700)
                    self.assertEqual(timestamps['user_data_started_at'], 1768438801)
                    self.assertGreater(float(str(timestamps['nix_ready_at'])), 1768438801)
                    if cached in ('identity', 'cloud-init'):
                        self.assertEqual(timestamps['instance_running_at'], 1768438800)
                    else:
                        self.assertNotIn('instance_running_at', timestamps)

    def test_box_start_and_end_log_the_fixture_facts(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        proc = root / 'proc'
        proc.mkdir()
        _ = (proc / 'cpuinfo').write_text('processor : 0\nmodel name : Fixture CPU: fast\n'
                                         + 'microcode : 0xa1\ncpu MHz : 2600.250\n\n'
                                         + 'processor : 1\ncpu MHz : 2800.500\n')
        _ = (proc / 'stat').write_text('cpu  1 2 3 4 5 6 7 8 9 10\ncpu0 11 12 13 14 15 16 17 18\n')
        _ = (proc / 'meminfo').write_text('MemTotal: 100000 kB\nSwapTotal: 42 kB\n')
        _ = (proc / 'cmdline').write_text('console=ttyS0 ami=ami-0123456789abcdef0 quiet '
                                         + 'box=i-01234567 user=123456789012 keep=1234567890123\n')
        sysfs = root / 'sys'
        for name, contents in {
            'devices/system/cpu/cpu0/cpufreq/scaling_driver': 'amd-pstate',
            'devices/system/cpu/cpu0/cpufreq/scaling_governor': 'performance',
            'devices/system/cpu/cpuidle/current_driver': 'acpi_idle',
            'devices/system/cpu/cpu0/cpuidle/state0/name': 'POLL',
            'devices/system/cpu/cpu0/cpuidle/state1/name': 'C1',
            'devices/system/cpu/vulnerabilities/meltdown': 'Not affected',
            'devices/system/cpu/vulnerabilities/spectre_v2': 'Mitigation: Retpolines',
            'kernel/mm/transparent_hugepage/enabled': 'always [madvise] never',
            'kernel/mm/transparent_hugepage/defrag': '[always] defer madvise never',
        }.items():
            path = sysfs / name
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text(contents + '\n')
        release = root / 'release'
        os.mkfifo(release)
        stubs = r'''
uname() {
    [ "$1" = -r ] && printf '6.12.1-fixture\n'
}
curl() {
    for url do :; done
    case "$url" in
        */api/token) read -r -t 2 token <&4 && printf '%s' "$token"; return ;;
    esac
    case "$*" in *'X-aws-ec2-metadata-token: fixture-token'*) ;; *) return 1;; esac
    case "$url" in
        */instance-life-cycle) printf spot ;;
        */instance-type) printf c7a.4xlarge ;;
        */placement/availability-zone-id) printf use2-az1 ;;
        */ami-id) printf ami-0123456789abcdef0 ;;
        *) return 1 ;;
    esac
}
'''
        start_log = gate_box.box_start_log().replace('/proc', shlex.quote(str(proc))).replace('/sys/', shlex.quote(str(sysfs)) + '/')
        script = (f'box_dir={shlex.quote(str(root))}\nexec 4<> {shlex.quote(str(release))}\n' + stubs
                  + gate_box.BOX_USAGE_LOG + gate_box.box_metadata_log() + start_log + 'printf "boot continues\n"\n'
                  + 'printf "fixture-token\n" >&4\nflock -s "$box_dir/boot.log" cat "$box_dir/boot.log"\n')
        readings = subprocess.check_output(['bash', '-eu', '-c', script], text=True, timeout=4)
        self.assertEqual(readings.splitlines(), [
            'box_start cpu_model=Fixture CPU: fast',
            'box_start microcode=0xa1',
            'box_start cpu_mhz=2600.250',
            'box_start kernel_release=6.12.1-fixture',
            'box_start kernel_cmdline=console=ttyS0 <id> quiet <id> <id> keep=1234567890123',
            'box_start cpu_ticks=user=1 nice=2 system=3 idle=4 iowait=5 irq=6 softirq=7 steal=8',
            'box_start swap_total_kib=42',
            'box_start cpufreq_driver=amd-pstate',
            'box_start cpufreq_governor=performance',
            'box_start cpuidle_driver=acpi_idle',
            'box_start cpuidle_states=POLL C1',
            'box_start cpu_vulnerabilities=meltdown=Not affected; spectre_v2=Mitigation: Retpolines',
            'box_start transparent_hugepage_enabled=always [madvise] never',
            'box_start transparent_hugepage_defrag=[always] defer madvise never',
            'boot continues',
            'box_start instance_life_cycle=spot',
            'box_start instance_type=c7a.4xlarge',
            'box_start availability_zone_id=use2-az1',
            'box_start ami_hash=' + sha256(b'ami-0123456789abcdef0').hexdigest()[:12],
        ])
        self.assertNotIn('ami-0123456789abcdef0', readings)
        self.assertNotIn('fixture-token', readings)
        (root / 'boot.log').unlink()
        _ = (proc / 'stat').write_text('cpu 11 12 13 14 15 16 17 18\n')
        _ = (proc / 'meminfo').write_text('SwapTotal: 0 kB\n')
        gate_box.log_box_end(root, proc)
        self.assertEqual((root / 'boot.log').read_text().splitlines(), [
            'box_end cpu_ticks=user=11 nice=12 system=13 idle=14 iowait=15 irq=16 softirq=17 steal=18',
            'box_end swap_total_kib=0',
        ])

    def test_box_log_reads_mark_failed_sources_unavailable(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = (root / 'stat').write_text('cpu 1 2 3 4 5 6 7 bad\n')
        script = gate_box.box_start_log().replace('/proc', shlex.quote(str(root))).replace('/sys/', shlex.quote(str(root)) + '/')
        stubs = 'uname() { return 1; }\ncurl() { return 22; }\n'
        script = (f'box_dir={shlex.quote(str(root))}\n' + stubs + gate_box.BOX_USAGE_LOG + gate_box.box_metadata_log()
                  + script + 'flock -s "$box_dir/boot.log" cat "$box_dir/boot.log"\n')
        readings = subprocess.check_output(['sh', '-eu', '-c', script], text=True, timeout=3)
        self.assertEqual(len(readings.splitlines()), 18)
        self.assertTrue(all(line.endswith('=unavailable') for line in readings.splitlines()), readings)
        (root / 'boot.log').unlink()
        gate_box.log_box_end(root, root)
        self.assertEqual((root / 'boot.log').read_text(),
                         'box_end cpu_ticks=unavailable\nbox_end swap_total_kib=unavailable\n')

    def test_box_cpu_work_runs_on_one_core_then_all_cores(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cpus = {0, 2, 4, 6}
        workers = threading.Barrier(len(cpus), timeout=2)
        midpoint_read = threading.Event()
        work_calls: dict[int, list[int]] = {}
        caller = threading.get_ident()
        proc = root / 'proc'
        proc.mkdir()
        _ = shutil.copyfile(Path(__file__).with_name('fixtures') / 'cpuinfo-smt', proc / 'cpuinfo')
        loadavg = proc / 'loadavg'
        _ = loadavg.write_text('0.10 0.20 0.30 1/100 4\n')

        def record_final_load() -> None:
            _ = loadavg.write_text('0.40 0.50 0.60 1/100 4\n')

        finished = threading.Barrier(len(cpus), action=record_final_load, timeout=2)
        clocks: dict[int, float] = {}

        def clock() -> float:
            thread = threading.get_ident()
            clocks[thread] = clocks.get(thread, 0.0) + 0.25
            return clocks[thread]

        readings: dict[tuple[int, int], int] = {}
        for cpu in cpus:
            msr = root / 'dev' / str(cpu) / 'msr'
            msr.parent.mkdir(parents=True)
            msr.touch()
            cpu_sys = root / 'sys' / f'cpu{cpu}'
            frequency = cpu_sys / ('cpufreq/base_frequency' if cpu < 4 else 'acpi_cppc/nominal_freq')
            frequency.parent.mkdir(parents=True)
            _ = frequency.write_text('2000000\n' if cpu < 4 else '2000\n')

        def read_msr(fd: int, size: int, offset: int) -> bytes:
            self.assertEqual(size, 8)
            cpu = int(Path(os.readlink(f'/proc/self/fd/{fd}')).parent.name)
            initial = (1 << 64) - 10
            count = readings.get((cpu, offset), 0)
            readings[cpu, offset] = count + 1
            delta = {0xe8: 100 + cpu * 5, 0xe7: 100}[offset]
            return ((initial + count * delta) % (1 << 64)).to_bytes(8, 'little')

        def work(name: str, password: bytes, salt: bytes, iterations: int) -> bytes:
            self.assertEqual((name, password, salt), ('sha256', b'gate', b'cpu'))
            thread = threading.get_ident()
            calls = work_calls.setdefault(thread, [])
            calls.append(iterations)
            if thread != caller and iterations != 2_250_000:
                self.assertEqual(iterations, 22_500_000)
                self.assertEqual(work_calls[caller], [4_500_000])
                if calls.count(iterations) == 1:
                    _ = workers.wait()
                else:
                    self.assertTrue(midpoint_read.wait(timeout=2))
                    _ = finished.wait()
            return b''

        cpuinfo = gate_box.box_cpuinfo

        def read_midpoint(path: Path) -> dict[int, dict[str, str]]:
            records = cpuinfo(path)
            midpoint_read.set()
            return records

        with (mock.patch.object(os, 'sched_setaffinity') as pin,
              mock.patch.object(os, 'sched_getaffinity', return_value=cpus),
              mock.patch.object(os, 'pread', side_effect=read_msr),
              mock.patch.object(gate_box, 'box_cpuinfo', side_effect=read_midpoint) as sample,
              mock.patch('time.monotonic', side_effect=clock),
              mock.patch('hashlib.pbkdf2_hmac', side_effect=work)):
            gate_box.log_box_cpu_work(root, proc, root / 'dev', root / 'sys')
        sample.assert_called_once_with(proc / 'cpuinfo')
        pin.assert_has_calls([mock.call(0, {cpu}) for cpu in cpus] * 2, any_order=True)
        self.assertEqual(pin.call_count, 2 * len(cpus))
        self.assertEqual(sum(calls.count(2_250_000) for calls in work_calls.values()), len(cpus))
        self.assertEqual(sum(calls.count(22_500_000) for calls in work_calls.values()), 2 * len(cpus))
        self.assertEqual(readings, {(cpu, offset): 2 for cpu in cpus for offset in (0xe8, 0xe7)})
        log = (root / 'boot.log').read_text()
        self.assertRegex(log, r'box_start cpu_work_one_s=[0-9]+\.[0-9]{3}\n')
        self.assertRegex(log, r'box_start cpu_work_all_s=[0-9]+\.[0-9]{3}\n')
        self.assertRegex(log, r'box_start cpu_work_per_cpu_s=min=[\d.]+ median=[\d.]+ max=[\d.]+\n')
        self.assertIn('box_start cpu_work_proc_mhz=min=2600.250 median=2900.625 max=3200.000\n', log)
        self.assertIn('box_start cpu_work_aperf_mhz=min=2000.000 median=2300.000 max=2600.000\n', log)
        self.assertIn('box_start cpu_work_load_before=0.10 0.20 0.30\n', log)
        self.assertIn('box_start cpu_work_load_after=0.40 0.50 0.60\n', log)
        self.assertTrue(log.endswith(
            'box_start cpu_logical=4\nbox_start cpu_physical_cores=2\nbox_start cpu_cores_per_socket=1,1\n'
            + 'box_start cpu_threads_per_core=2\nbox_start cpu_sockets=2\n'))

    def test_box_cpu_work_logs_unavailable_for_failed_reads(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with (mock.patch.object(os, 'sched_getaffinity', return_value={0}),
              mock.patch.object(os, 'sched_setaffinity'),
              mock.patch('hashlib.pbkdf2_hmac', return_value=b'')):
            gate_box.log_box_cpu_work(root, root, root, root)
        log = (root / 'boot.log').read_text()
        self.assertIn('box_start cpu_work_proc_mhz=unavailable\n', log)
        self.assertIn('box_start cpu_work_aperf_mhz=unavailable\n', log)
        self.assertIn('box_start cpu_work_load_before=unavailable\n', log)
        self.assertIn('box_start cpu_work_load_after=unavailable\n', log)
        self.assertIn('box_start cpu_logical=unavailable\n', log)
        self.assertIn('box_start cpu_work_per_cpu_s=min=', log)

    def test_cpu_work_excludes_uploads_until_it_finishes(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        python = root / 'python3'
        _ = python.write_text(
            '#!/bin/sh\n'
            + 'if flock -n "$box_dir/upload.lock" true; then exit 1; fi\n'
            + 'echo "The sample holds the upload lock."\n')
        python.chmod(0o700)
        boot = gate_box.user_data({'step': 'size'}, 'f' * 40, 20, 5, 1800)
        session = trial_tests.boot_session(boot).split(gate_box.box_metadata_log(), 1)[0]
        result = subprocess.run(['bash', '-ec', session + '\nflock -n "$box_dir/upload.lock" true\n'],
            env={**os.environ, 'box_dir': str(root), 'PATH': f'{root}{os.pathsep}{os.environ["PATH"]}'},
            capture_output=True, text=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertIn('The sample holds the upload lock.', result.stdout)

    def test_end_sample_precedes_metadata_wait_and_final_put_skips_the_periodic_lock(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log = root / 'boot.log'
        _ = (root / 'stat').write_text('cpu 1 2 3 4 5 6 7 8\n')
        _ = (root / 'meminfo').write_text('SwapTotal: 0 kB\n')
        metadata_checked = threading.Event()
        uploads: list[str] = []
        flock = fcntl.flock

        def observe_lock(file: TextIO, operation: int) -> None:
            if operation == fcntl.LOCK_SH:
                metadata_checked.set()
            flock(file, operation)

        def final_upload() -> None:
            gate_box.log_box_end(root, root)
            gate_box.wait_for_metadata(root)
            uploads.append(log.read_text())

        with (mock.patch.object(fcntl, 'flock', side_effect=observe_lock), ThreadPoolExecutor(max_workers=1) as pool,
              log.open('a') as metadata, (root / 'upload.lock').open('a') as periodic):
            flock(metadata, fcntl.LOCK_EX)
            flock(periodic, fcntl.LOCK_EX)
            final = pool.submit(final_upload)
            self.assertTrue(metadata_checked.wait(TEST_HANG_GUARD_SECS))
            self.assertIn('box_end cpu_ticks=user=1 nice=2', log.read_text())
            self.assertEqual(uploads, [])
            _ = metadata.write('box_start ami_hash=fixture\n')
            metadata.flush()
            flock(metadata, fcntl.LOCK_UN)
            final.result(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(uploads, ['box_end cpu_ticks=user=1 nice=2 system=3 idle=4 iowait=5 irq=6 softirq=7 steal=8\n'
                                   + 'box_end swap_total_kib=0\nbox_start ami_hash=fixture\n'])

    def test_the_browser_read_fills_the_cache_and_ends_when_files_are_absent(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        command, folder = root / 'bin/chromium', root / 'unwrapped/libexec/chromium'
        command.parent.mkdir()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, PATH=str(command.parent))))

        def log() -> str:
            (root / 'boot.log').unlink(missing_ok=True)
            reader = gate_box.start_browser_read(root)
            reader.join(TEST_HANG_GUARD_SECS)
            self.assertFalse(reader.is_alive())
            return (root / 'boot.log').read_text() if (root / 'boot.log').exists() else ''

        with self.subTest('the command is absent'):
            self.assertEqual(log(), '')
        for name, text in (('the command names no program file', b'#!/bin/sh\n'), ('the command is a program', b'\x7fELF\xff'),
                           ('the files are absent', f'#!/bin/sh\nexec "{folder}/chromium"  "$@"\n'.encode())):
            with self.subTest(name):
                _ = command.write_bytes(text)
                command.chmod(0o700)
                self.assertEqual(log(), '')
        folder.mkdir(parents=True)
        for name, size in (('chromium', 20), ('resources.pak', 9), ('icudtl.dat', 1), ('large-unused.pak', 30)):
            with (folder / name).open('wb') as output:
                _ = output.truncate(size * 1024 ** 2)
        with self.subTest('all files are present'):
            self.assertRegex(log(), r'^\S+Z browser files read: 30 MiB in \d+\.\d s\n$')
        with self.subTest('the guest ends during a read that never ends'):
            code = '''import sys, threading
from pathlib import Path
from unittest import mock
from scripts.aws_target import gate_box

def never_ends(path, mode='r', *args, **words):
    if mode == 'rb':
        reading.set()
        threading.Event().wait()
    return ordinary_open(path, mode, *args, **words)

ordinary_open, reading = Path.open, threading.Event()
with mock.patch.object(Path, 'open', never_ends):
    gate_box.start_browser_read(Path(sys.argv[1]))
    assert reading.wait({guard})
'''.replace('{guard}', str(TEST_HANG_GUARD_SECS))
            reply = subprocess.run([sys.executable, '-c', code, str(root)], cwd=ROOT, capture_output=True, text=True,
                                   timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(reply.returncode, 0, reply.stdout + reply.stderr)

    def test_production_boot_has_absolute_expiry_and_no_type_package(self) -> None:
        links = {'production': 'true', 'gate_time_limit_s': '2.5', 'expires': '1800000000', 'step': 'size',
                 'guest': 'https://fixture.invalid/requests/attempt.guest.py', 'request': 'https://fixture.invalid/requests/attempt.json',
                 'result': 'https://fixture.invalid/artifacts/attempt/result.json',
                 'log': 'https://fixture.invalid/artifacts/attempt/gate.log'}
        with mock.patch.dict(os.environ, {'CONF_DIR': str(ROOT / 'config')}):
            script = gate_box.user_data(links, 'fixture-revision', 20, 5, 1800)
        self.assertLessEqual(len(script.encode()), 16384)
        _, script = unpack_boot_script(script)
        cargo = gate_box.user_data({**links, 'cargo_source': 'https://fixture.invalid/source/cargo.pack',
                                    'source_sha256': 'a' * 64, 'cargo_sha256': 'b' * 64, 'image_tools': 'true'},
                                   'fixture-revision', 20, 5, 1800)
        self.assertLessEqual(len(cargo.encode()), 16384)
        self.assertIn('ln -sf "$(command -v id)" /usr/bin/id', unpack_boot_script(cargo)[1])
        self.assertIn('--on-calendar=@1800000000', script)
        self.assertIn('shutdown -h now', script)
        self.assertRegex(script, r'while sleep 5(?:;| &&)')
        self.assertNotIn('aws s3 cp', script)
        self.assertNotIn('instance-id', script)
        self.assertIn('github:NixOS/nixpkgs/fixture-revision#awscli2', script)
        self.assertNotIn('#basedpyright', script)
        self.assertIn('#chromium', script)
        self.assertIn('github:NixOS/nixpkgs/fixture-revision#bubblewrap', script)
        self.assertIn('stage=bwrap unavailable: bwrap or unprivileged user namespaces do not work for gate-trial', script)
        objects = {
            'source': 'source/' + 'a' * 64 + '.bundle',
            'style': 'source/attempt.style.tar.gz',
            'guest': 'requests/attempt.guest.py',
            'request': 'requests/attempt.json',
            'log': 'artifacts/attempt/gate.log',
            'result': 'artifacts/attempt/result.json',
            'boot_error': 'artifacts/attempt/boot-error.json',
            'module_seconds': 'requests/attempt.module_seconds.json',
        }
        for token in ('', 'a' * 900):
            with self.subTest(session_token=bool(token)):
                credentials = s3_presign.SigningKey('a' * 20, 'b' * 40, token)
                signed = {key: s3_presign.presign('PUT' if key in ('log', 'result', 'boot_error') else 'GET',
                          'fixture.s3.us-west-2.amazonaws.com', path, 'us-west-2', credentials,
                          datetime.fromtimestamp(1800000000, UTC), 3600) for key, path in objects.items()}
                full = {**links, **signed, 'attempt': 'a' * 32, 'region': 'us-west-2', 'mode': 'gate',
                        'commit': 'a' * 40, 'tree': 'b' * 40, 'instance_type': 'c7a.4xlarge',
                        'origin': 'https://example.invalid/team/project.git'}
                full['style_sha256'] = 'b' * 64
                parallel = gate_box.user_data(full, 'f' * 40, 20, 5, 1800)
                self.assertLessEqual(len(parallel.encode()), 16384)
                _, parallel = unpack_boot_script(parallel)
                self.assertIn('gate_profile() {', trial_tests.boot_session(parallel))
                self.assertIn('nix-store --import', parallel)
                self.assertNotIn('PATH="$box_dir/style:', parallel)
                self.assertIn('sys.exit(boot_with_source(bootstrap, image_tools=False))', parallel)
                serial = gate_box.user_data({**full, 'paired': 'true'}, 'f' * 40, 20, 5, 1800)
                self.assertLessEqual(len(serial.encode()), 16384)
                _, serial = unpack_boot_script(serial)
                self.assertNotIn('gate_profile() {', trial_tests.boot_session(serial))
                for url in signed.values():
                    self.assertIn(url, parallel)
                    self.assertIn(url, serial)
        result = subprocess.run(['sh', '-n'], input=script, text=True, capture_output=True,
                                timeout=TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(gate_box.GUEST, script)
        self.assertNotIn(base64.b64encode(gate_box.GUEST.encode()).decode(), script)
        for name in ('guest.py', 'request.json'):
            with self.subTest(download=name):
                self.assertIn(f'-o "$box_dir/{name}"', script)
        session = trial_tests.boot_session(script)
        self.assertLess(session.index("gate_curl 'GET guest'"), session.index('exec python3'))
        check = session.index('if ! bwrap --ro-bind / / true; then')
        self.assertLess(session.index('stage=tools ready'), check)
        self.assertLess(session.index('runuser -u gate-trial'), check)
        self.assertLess(session.index('export PATH="/run/current-system/sw/bin:$tool_path:$PATH"'), check)
        # The fixtures expect the natedev layout: /build and /session exist, and tools run from the system profile.
        self.assertLess(session.index('install -d -m 1775 -o root -g users /build'), session.index('runuser -u gate-trial'))
        self.assertLess(session.index('install -d -m 755 -o gate-trial -g users /session'), session.index('runuser -u gate-trial'))
        profile = session.index('cp -a /run/current-system/sw/bin/. "$box_dir/tool-profile/"')
        self.assertLess(profile, session.index('ln -sf "$tool" "$box_dir/tool-profile/"'))
        self.assertLess(session.index('ln -sf "$tool" "$box_dir/tool-profile/"'),
                        session.index('mount --bind "$box_dir/tool-profile" /run/current-system/sw/bin'))
        self.assertLess(check, session.index('stage=bwrap ready'))
        self.assertLess(session.index('stage=bwrap ready'), session.index('exec python3'))
        # The box has no fonts: fontconfig reads the font folders of the pinned packages.
        self.assertIn('shell "$@" --command bash -ec', script)
        self.assertTrue(script.rstrip().endswith('gate-tools "$@"'), script[-200:])
        self.assertLess(session.index('path-info "$@"'), session.index('runuser -u gate-trial'))
        self.assertLess(session.index('export PATH="/run/current-system/sw/bin:$tool_path:$PATH"'),
                        session.index('export FONTCONFIG_FILE="$box_dir/fonts.conf"'))
        self.assertLess(session.index('export FONTCONFIG_FILE="$box_dir/fonts.conf"'), check)

    def test_the_tool_profile_links_each_pinned_tool_and_the_first_folder_wins(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = Path('/nix/store')
            if not store.is_dir():
                self.skipTest('requires a Nix store')
            # The loop reads only /nix/store folders, so the fixture uses two real store bin folders.
            folders = tuple(dict.fromkeys(Path(os.path.realpath(found)).parent for name in ('sh', 'python3', 'git')
                                          if (found := shutil.which(name)) and found.startswith('/')))
            folders = tuple(folder for folder in folders if folder.is_relative_to(store))
            if len(folders) < 2:
                self.skipTest('requires two tool folders in the Nix store')
            script = gate_box.user_data({'production': 'true', 'expires': '1800000000', 'step': 'size',
                                         'guest': 'https://fixture.invalid/guest.py',
                                         'result': 'https://fixture.invalid/result.json',
                                         'log': 'https://fixture.invalid/gate.log'}, 'f' * 40, 20, 5, 1800)
            _, boot = unpack_boot_script(script)
            session = trial_tests.boot_session(boot)
            start = session.index('cp -a /run/current-system/sw/bin/. "$box_dir/tool-profile/"')
            loop = session[session.index('\n', start) + 1:session.index('ln -sf "$(command -v python3)"')]
            profile = root / 'tool-profile'
            profile.mkdir()
            (profile / 'stale').symlink_to('/nonexistent')
            # The loop needs ln from a folder outside the store, as on the box.
            system = os.path.dirname(shutil.which('ln') or '/bin/ln')
            result = subprocess.run(['sh', '-ec', loop], env={'PATH': ':'.join(map(str, folders)) + ':' + system,
                                    'box_dir': str(root)}, text=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS,
                                    check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            first = {tool.name: tool for tool in folders[0].iterdir() if os.access(tool, os.X_OK) and not tool.is_dir()}
            self.assertTrue(first)
            for name, tool in first.items():
                with self.subTest(tool=name):
                    self.assertEqual(os.readlink(profile / name), str(tool))
            self.assertEqual(os.readlink(profile / 'stale'), '/nonexistent')

    def test_full_gate_downloads_program_and_request_without_inlining_modules(self) -> None:
        modules = [f'scripts/fixture/test_module_{index:04d}.py' for index in range(740)]
        links = {'production': 'true', 'gate_time_limit_s': '2.5', 'expires': '1800000000', 'step': 'size',
                 'attempt': 'a' * 32, 'commit': 'b' * 40, 'tree': 'c' * 40, 'mode': 'gate',
                 'origin': 'https://example.invalid/team/project.git', 'source': 'https://fixture.invalid/source/' + 'd' * 64 + '.bundle',
                 'guest': 'https://fixture.invalid/requests/attempt.guest.py', 'request': 'https://fixture.invalid/requests/attempt.json',
                 'log': 'https://fixture.invalid/artifacts/attempt/gate.log',
                 'result': 'https://fixture.invalid/artifacts/attempt/result.json'}
        script = gate_box.user_data(links, 'f' * 40, 20, 5, 1800)
        self.assertLess(len(base64.b64encode(script.encode())), 25600)
        _, script = unpack_boot_script(script)
        self.assertIn('set -eu\numask 077\n', script)
        self.assertNotIn('test_module_', script)
        self.assertNotIn('"modules"', script)
        self.assertNotIn(base64.b64encode(gate_box.GUEST.encode()).decode(), script)
        session = trial_tests.boot_session(script)
        downloads = session[:session.index('chown -R')].replace('4_500_000', '1')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _ = (root / 'source.py').write_text(gate_box.GUEST)
            _ = (root / 'manifest.json').write_text(json.dumps({'modules': modules}))
            curl = root / 'curl'
            _ = curl.write_text('#!/bin/sh\ncase "$*" in *169.254.169.254*) exit 22 ;; esac\n'
                                + 'while [ "$1" != "--config" ]; do shift; done\n'
                                + 'config=$2\nwhile [ "$1" != "-o" ]; do shift; done\n'
                                + 'case "$config" in */guest.curl) cp "$FIXTURE/source.py" "$2" ;;'
                                + ' */request.curl) cp "$FIXTURE/manifest.json" "$2" ;; *) exit 1 ;; esac\n')
            curl.chmod(0o700)
            result = subprocess.run(['sh', '-ec', 'umask 077\n' + downloads + 'mkdir "$box_dir/session-directory"\n'],
                env={**os.environ, 'PATH': str(root) + os.pathsep + os.environ['PATH'], 'FIXTURE': str(root), 'box_dir': str(root)},
                text=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / 'session-directory').stat().st_mode & 0o777, 0o755)
            self.assertEqual((root / 'guest.py').read_text(), gate_box.GUEST)
            self.assertEqual(json.loads((root / 'request.json').read_text()), {'modules': modules})

    def test_guest_checks_the_current_files_hash_and_both_trees(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo = root / 'source'
            repo.mkdir()
            _ = gate_source.git(repo, 'init', '-q')
            _ = gate_source.git(repo, 'config', 'user.name', 'Fixture')
            _ = gate_source.git(repo, 'config', 'user.email', 'fixture@example.invalid')
            _ = (repo / 'removed').write_text('Historical file')
            _ = gate_source.git(repo, 'add', 'removed')
            historical_blob = gate_source.git(repo, 'rev-parse', ':removed')
            _ = gate_source.git(repo, 'commit', '-qm', 'Fixture history')
            previous = gate_source.git(repo, 'rev-parse', 'HEAD')
            _ = gate_source.git(repo, 'rm', 'removed')
            _ = (repo / 'tracked').write_text('Main file')
            _ = gate_source.git(repo, 'add', 'tracked')
            _ = gate_source.git(repo, 'commit', '-qm', 'Fixture main')
            main = gate_source.git(repo, 'rev-parse', 'HEAD')
            _ = (repo / 'tracked').write_text('Candidate file')
            _ = gate_source.git(repo, 'commit', '-qam', 'Fixture candidate')
            candidate = gate_source.git(repo, 'rev-parse', 'HEAD')
            gate_source.archive(repo, root, (candidate, main))
            archive = root / gate_source.SOURCE_ARCHIVE
            links = {'commit': candidate, 'tree': gate_source.git(repo, 'rev-parse', 'HEAD^{tree}'),
                     'origin': 'https://example.invalid/team/project.git',
                     'source_sha256': gate_source.archive_sha256(archive)}
            request: dict[str, object] = {'origin_main': main,
                'origin_main_tree': gate_source.git(repo, 'rev-parse', main + '^{tree}')}

            def get(name: str, destination: Path) -> None:
                self.assertEqual(name, 'source')
                _ = destination.write_bytes(archive.read_bytes())

            box = root / 'valid'
            box.mkdir()
            checkout = gate_box.restore_current_files(box, links, request, get)
            self.assertEqual(gate_source.git(checkout, 'rev-parse', 'HEAD'), candidate)
            self.assertEqual(gate_source.git(checkout, 'rev-parse', 'origin/main'), main)
            self.assertEqual(gate_source.git(checkout, 'show', 'origin/main:tracked'), 'Main file')
            self.assertEqual((checkout / 'tracked').read_text(), 'Candidate file')
            self.assertEqual(set(gate_source.git(checkout, 'rev-list', '--all').splitlines()), {candidate, main})
            lookup = subprocess.run(['git', '-C', str(checkout), 'cat-file', '--batch-check'],
                input=f'{previous}\n{historical_blob}\n', text=True, capture_output=True, check=True)
            self.assertEqual(lookup.stdout.splitlines(), [f'{previous} missing', f'{historical_blob} missing'])
            self.assertFalse((box / gate_source.SOURCE_ARCHIVE).exists())

            paired = root / 'paired'
            paired.mkdir()
            paired_request: dict[str, object] = {
                **request, 'task': 'paired',
                'base': {'commit': main, 'tree': request['origin_main_tree']},
                'changed': {'commit': candidate, 'tree': links['tree']},
            }
            changed = gate_box.restore_current_files(paired, links, paired_request, get)
            # Load the queue reader without starting the Mac process scan.
            reader: dict[str, object] = {}
            script = queue_view.mac_build_script().partition('\n')[2]
            exec(script.partition('print(json.dumps(read_reading()))')[0], reader)
            repository_name = cast(Callable[[str], str], reader['repository_name'])
            for worktree in (checkout, paired / 'base', changed):
                with self.subTest(checkout=worktree.name, reader='queue'):
                    self.assertEqual(repository_name(str(worktree)), 'project')
                with self.subTest(checkout=worktree.name, reader='git'):
                    self.assertEqual(gate_source.git(worktree, 'remote', 'get-url', 'origin'), links['origin'])

            relative = root / 'relative'
            relative.mkdir()
            origin = '--cache/project.git'
            local = gate_box.restore_current_files(relative, {**links, 'origin': origin}, request, get)
            self.assertEqual(gate_source.git(local, 'remote', 'get-url', 'origin'), origin)

            missing = root / 'missing'
            missing.mkdir()
            with self.assertRaises(gate_box.GuestSourceRejected):
                _ = gate_box.restore_current_files(missing, {k: v for k, v in links.items() if k != 'origin'}, request, get)

            for field, diagnostic in (('source_sha256', 'source checksum'),
                                      ('tree', 'commit or tree'), ('origin_main_tree', 'commit or tree')):
                with self.subTest(field=field):
                    box = root / field
                    box.mkdir()
                    modified_links = {**links, field: '0' * 64} if field in links else links
                    modified_request = {**request, field: '0' * 40} if field in request else request
                    with self.assertRaisesRegex(gate_box.GuestSourceRejected, diagnostic):
                        _ = gate_box.restore_current_files(box, modified_links, modified_request, get)

    def test_private_boot_uses_only_verified_nix_store_paths(self) -> None:
        links = {**dict.fromkeys(('guest', 'request', 'log', 'result', 'boot_error'), 'https://example.invalid/fixture'),
                 'production': 'true', 'expires': '1800000000', 'step': 'size'}
        paths = ('/nix/store/' + 'a' * 32 + '-fixture',)
        script = gate_box.user_data(links, 'a' * 40, 20, 5, 30, tool_paths=paths)
        self.assertLess(len(script.encode()), 16 * 1024)
        _, script = unpack_boot_script(script)
        self.assertNotIn('github', script)
        self.assertIn('set -- ' + paths[0], script)
        self.assertIn('path-info --recursive "$@"', script)
        self.assertIn('copy --from https://cache.nixos.org "$@"', script)
        self.assertIn('shell "$@"', script)
        self.assertIn("message='GateToolsUnavailable'", script)

    def test_production_boot_early_errors_with_local_stubs(self) -> None:
        self.production_boot_stubs(('', 'boot', 'nix', 'tools shell', 'tools ready', 'bwrap unavailable'))

    def test_production_boot_later_stages_and_saved_files_with_local_stubs(self) -> None:
        self.production_boot_stubs(('source ready', 'tests start', 'result upload', 'saved guest', 'old summary'))

    def test_production_boot_overlap_with_local_stubs(self) -> None:
        self.production_boot_stubs(('overlap', 'overlap bwrap unavailable', 'overlap version start',
                                    'overlap copy exited', 'overlap signal', 'overlap timing 503'))

    def test_production_boot_prepared_image_with_local_stubs(self) -> None:
        self.production_boot_stubs(('image tools', 'image bwrap unavailable', 'image overlap'))

    def test_guest_compresses_filtered_results_and_log_errors(self) -> None:
        self.production_boot_stubs(('', 'final log upload'), compressed=True)
        self.production_boot_stubs(('',), candidate_change='old transfer', compressed=True)

    def test_transfer_failures_remove_signed_urls_from_boot_and_result(self) -> None:
        self.production_boot_stubs(('source download', 'timings download', 'final log upload',
                                    'paired request download'))

    def test_older_candidate_error_is_safe_in_bootstrap_records(self) -> None:
        self.production_boot_stubs(('',), candidate_change='old transfer')

    def test_signaled_shell_log_put_is_safe_in_boot_log(self) -> None:
        self.production_boot_stubs(('shell log signal',))

    def test_shell_boot_error_filters_the_completed_record(self) -> None:
        self.production_boot_stubs(('boot error record',))

    def test_shell_retries_the_source_rejection_after_the_guest_put_fails(self) -> None:
        self.production_boot_stubs(('source rejection upload',))

    def test_production_boot_powers_off_when_the_error_record_write_fails(self) -> None:
        self.production_boot_stubs(('boot error write',))

    def test_signed_shell_transfers_suppress_curl_output_and_shell_traces(self) -> None:
        signed = 'https://fixture.invalid/artifact?signature=' + TRANSFER_MARKER
        links = {**dict.fromkeys(('guest', 'request', 'log', 'result', 'boot_error'), signed), 'step': 'size'}
        script = gate_box.user_data(links, 'fixture-revision', 20, 5, 1800)
        self.assertTrue(script.startswith('#!/bin/sh\nset +x +v\n'))
        _, script = unpack_boot_script(script)
        session = trial_tests.boot_session(script)
        self.assertTrue(session.startswith('set +x +v\n'))
        self.assertFalse(TRANSFER_MARKER in session)
        curls = [line for line in script.splitlines() if 'gate_curl ' in line]
        self.assertEqual(len(curls), 6)
        for line in curls:
            self.assertTrue('--config ' in line)
            self.assertFalse(TRANSFER_MARKER in line)
        transfer_commands = [line for line in script.splitlines() if 'http_code=$(curl ' in line]
        self.assertEqual(len(transfer_commands), 2)
        for line in transfer_commands:
            self.assertTrue("--write-out " in line and '2>/dev/null' in line)
            self.assertFalse('--show-error' in line)

    def test_candidate_renamed_suite_runner_uses_its_own_entry_point(self) -> None:
        self.production_boot_stubs(('',), candidate_change='rename')

    def test_candidate_accepts_the_affected_suite_mode(self) -> None:
        for deadline_stop in ('', 'history limit', 'request lifetime'):
            with self.subTest(deadline_stop=deadline_stop):
                self.production_boot_stubs(('',), mode=gate.SuiteMode.TARGETED, deadline_stop=deadline_stop)

    def test_candidate_accepts_the_new_suite_mode_values(self) -> None:
        for mode in gate.SuiteMode:
            with self.subTest(mode=mode):
                self.production_boot_stubs(('transient result upload',), mode=mode)

    def test_candidate_without_entry_point_publishes_named_refusal(self) -> None:
        self.production_boot_stubs(('',), candidate_change='missing')

    def test_guest_startup_imports_the_embedded_sibling(self) -> None:
        self.production_boot_stubs(('overlap', 'tests start'), candidate_change='startup sibling')

    def test_bootstrap_renders_with_mock_process_memory_mib(self) -> None:
        code = '''import inspect
from unittest import mock
from scripts.lib.python_startup import sitecustomize as python_startup
from scripts.production import gate
with mock.patch.object(gate, 'process_memory_mib'):
    from scripts.aws_target import gate_box
    compile(gate_box.GUEST, '<bootstrap>', 'exec')
    startup = repr(inspect.getsource(python_startup))
    assert startup in gate_box.GUEST
    assert 'inspect.getsource' not in gate_box.GUEST
'''
        reply = subprocess.run([sys.executable, '-c', code], cwd=ROOT, capture_output=True, text=True,
                               timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(reply.returncode, 0, reply.stdout + reply.stderr)

    def production_boot_stubs(self, failures: tuple[str, ...], *, candidate_change: str = '',
                              mode: gate.SuiteMode = gate.SuiteMode.GATE, deadline_stop: str = '',
                              compressed: bool = False) -> None:
        stages = ['boot', 'tool preparation', 'tools ready', 'bwrap ready', 'tools checked',
                  'source ready', 'tests start', 'result upload']
        boot_errors = {
            'boot': 'The box failed at stage boot (exit 7)',
            'boot error record': 'The box failed at stage boot (exit 7)',
            'nix': 'Tool preparation failed (exit 7)',
            'tools shell': 'Tool preparation failed (exit 7)',
            'tools ready': 'The box failed at stage tools ready (exit 7)',
            'bwrap unavailable': 'stage=bwrap unavailable: bwrap or unprivileged user namespaces do not work for gate-trial (exit 1)',
            'overlap bwrap unavailable': 'stage=bwrap unavailable: bwrap or unprivileged user namespaces do not work for gate-trial (exit 1)',
            'result upload': 'The box failed at stage result upload (exit 1)',
            'paired request download': 'The box failed at stage tools ready (exit 7)',
            'source rejection upload': 'GuestSourceRejected: source checksum differs',
        }
        for boot_case in failures:
            image_tools = boot_case.startswith('image ')
            failure = '' if boot_case == 'image tools' else boot_case.removeprefix('image ')
            with self.subTest(boot_case=boot_case), tempfile.TemporaryDirectory() as temporary, ExitStack() as pipes:
                root = Path(temporary)
                tools, box, repo = root / 'bin', root / 'box', root / 'repo'
                tools.mkdir()
                (root / 'home').mkdir()
                if failure.startswith('overlap'):
                    for name in ('clone-started', 'clone-release'):
                        pipe = root / name
                        os.mkfifo(pipe)
                        _ = pipes.callback(os.close, os.open(pipe, os.O_RDWR))
                if failure == 'boot error write':
                    (box / 'boot-error.json').mkdir(parents=True)
                if failure == 'boot error record':
                    box.mkdir()
                    _ = (box / 'boot-error.json').write_text('{"verdict":"error","error":"previous boot"}')
                for name in ('scripts', 'scripts/production', 'scripts/aws_target', 'scripts/lib', 'scripts/test_times', 'config'):
                    folder = repo / name
                    folder.mkdir(parents=True, exist_ok=True)
                    if name != 'config':
                        _ = (folder / '__init__.py').write_text('')
                library = repo / 'scripts/lib'
                _ = (library / 'py').write_text('#!/bin/sh\nexec python3 "$@"\n')
                self.assertFalse((library / 'python_startup/sitecustomize.py').exists())
                _ = (library / 'cancellation.py').write_bytes((ROOT / 'scripts/lib/cancellation.py').read_bytes())
                for name in ('conf.py', 'conf_reads.py'):
                    _ = (library / name).write_bytes((ROOT / 'scripts/lib' / name).read_bytes())
                _ = (library / 'build_folders.py').write_text(
                    'from pathlib import Path\ndef configured_gate_root(): return Path("/fixture/gate-root")\n')
                _ = (repo / 'config/cloud_gate.conf').write_text(
                    '# range: 10..300\nresult_margin_s=60\n# range: 0.001..\ngate_box_module_memory_gib=5.5\n')
                _ = (repo / 'scripts/test_times/module_run.py').write_text(
                    f'RECORD_USED_READS = {module_run.RECORD_USED_READS!r}\n')
                _ = (repo / 'scripts/production/gate.py').write_text(
                    'from __future__ import annotations\nfrom types import SimpleNamespace\nfrom enum import Enum\nfrom typing import override\nimport os\n'
                    + inspect.getsource(gate.SuiteMode)
                    + 'BoxModuleMemoryStop = lambda gib: SimpleNamespace(gib=gib)\n'
                    + 'WholeMachine = lambda times, *, module_memory_stop: SimpleNamespace(module_memory_stop=module_memory_stop, timings=times)\n'
                    + 'SelectedModules = tuple\nGateBoxParent = lambda path: f"box {path}"\n'
                    + 'gate_record = SimpleNamespace(GateTimeLimit=lambda seconds: seconds, NoGateTimeLimit=lambda reason: reason)\n'
                    + 'def box_type_dirs(requested, checker): return (*requested, checker)\n'
                    + 'start_gate_job = None\n'
                    + 'def run_suites(*args, **kwargs):\n'
                    + '    if os.environ["FAIL_STAGE"] == "tests start": raise RuntimeError("fixture tests start failure")\n'
                    + '    with open(os.environ["FIXTURE"] + "/received-types", "w") as output: output.write(" ".join(args[1]))\n'
                    + '    with open(os.environ["FIXTURE"] + "/received-limit", "w") as output: output.write(str(kwargs["time_limit"]))\n'
                    + '    with open(os.environ["FIXTURE"] + "/received-mode", "w") as output: output.write(kwargs["mode"].value)\n'
                    + '    with open(os.environ["FIXTURE"] + "/received-location", "w") as output: output.write(kwargs["suite_location"])\n'
                    + '    with open(os.environ["FIXTURE"] + "/received-timings", "w") as output:\n'
                    + '        output.write(str(kwargs["machine"].timings))\n'
                    + '    with open(os.environ["FIXTURE"] + "/received-memory-stop", "w") as output:\n'
                    + '        output.write(str(kwargs["machine"].module_memory_stop.gib))\n'
                    + '    with open(os.environ["FIXTURE"] + "/received-record", "w") as output: output.write(os.environ.get("RECORD_USED_READS", ""))\n'
                    + ('    report = "time limit: fixture deadline"\n' if deadline_stop else '    report = ""\n')
                    + '    return SimpleNamespace(passed=not report, jobs=(), seconds=1, peak_memory_mib=0, time_limit_report=report)\n')
                candidate_guest = gate_box.CANDIDATE_GUEST
                if failure == 'old summary':
                    line = "    with timed(result, 'result_summary'):\n"
                    summary = candidate_guest.split(line, 1)[1].split('except BaseException:', 1)[0]
                    candidate_guest = candidate_guest.replace(line + summary, textwrap.indent(textwrap.dedent(summary), '    '))
                _ = (repo / 'scripts/aws_target/gate_box.py').write_text(
                    'import json\nfrom pathlib import Path\nfrom typing import cast\n'
                    + f'GUEST_TRANSFERS = {gate_box.GUEST_TRANSFERS!r}\n'
                    + f'PAIRED_GUEST = {gate_box.PAIRED_GUEST!r}\n'
                    + f'CANDIDATE_GUEST = {candidate_guest!r}\n'
                    + 'import os\nfrom types import SimpleNamespace\nstyle_tools = SimpleNamespace(STYLE="style", BASE="style_base", PROGRAM="cargo-style")\n'
                    + inspect.getsource(gate_box.module_path)
                    + inspect.getsource(gate_box.run_guest)
                    + '\ndef encode_run(run): return {"passed": run.passed}\n'
                    + 'def completion_record(*args, **kwargs): return {"kind": "gate_run"}\n')
                if candidate_change == 'rename':
                    for relative in ('scripts/aws_target/gate_box.py', 'scripts/production/gate.py'):
                        path = repo / relative
                        _ = path.write_text(path.read_text().replace('run_suites', 'candidate_suites'))
                elif candidate_change == 'missing':
                    path = repo / 'scripts/aws_target/gate_box.py'
                    _ = path.write_text(path.read_text().replace('def run_guest(', 'def old_guest('))
                elif candidate_change == 'old transfer':
                    _ = (repo / 'scripts/aws_target/gate_box.py').write_text('''import subprocess
from urllib.parse import urlsplit

def run_guest(root, links, result):
    url = links['source']
    parsed = urlsplit(url)
    partial = parsed.path + '?' + parsed.query
    result['log_error'] = 'Older upload failed for ' + partial
    (root / 'gate.log').write_text('Older transfer log: ' + url + '\\n')
    raise subprocess.CalledProcessError(22, ['curl', url])
''')
                elif candidate_change == 'startup sibling':
                    path = repo / 'scripts/aws_target/gate_box.py'
                    _ = path.write_text(path.read_text() + '''
import sys
startup = sys.modules['_devtools_python_startup']
proof = startup.runtime_test_proof
repo = Path(__file__).resolve().parents[2]
assert Path(proof.__file__) == repo / 'scripts/lib/python_startup/runtime_test_proof.py'
assert not Path(proof.__file__).exists()
assert proof.checkout_root(str(repo)) == str(repo)
''')
                guest = gate_box.GUEST
                if failure == 'overlap version start':
                    # An absolute path prevents Python from trying the host cargo after the stub fails to start.
                    cargo = str(tools / 'cargo')
                    guest = guest.replace("subprocess.run([name, '--version']",
                                          f"subprocess.run([{cargo!r} if name == 'cargo' else name, '--version']")
                saved_guest = '\n# Saved guest program\n' if failure == 'saved guest' else ''
                _ = (root / 'source.py').write_text(guest + saved_guest)
                source_fields = ({'source_form': 'current-files', 'origin_main_tree': 'e' * 40}
                                 if failure == 'source rejection upload' else {})
                _ = (root / 'request.json').write_text(json.dumps({
                    'clone_url': 'https://example.invalid/repo.git', 'origin_main': 'b' * 40, 'modules': [],
                    'mode': mode.value, 'type_dirs': ['scripts'], 'type_checker': 'basedpyright==1.39.10',
                    'head': 'e' * 40, 'dirty_paths': ['scripts/fixture/test_one.py'], **source_fields,
                    # Only a merge gate request asks the box to record used reads.
                    **({'record_used_reads': True} if mode is gate.SuiteMode.GATE else {})}))
                # Isolated mode, no site import and late imports keep each stub start small.
                stub = '#!' + sys.executable + ' -IS\n' + r'''import os, pathlib, sys
root = pathlib.Path(os.environ['FIXTURE'])
name, args = pathlib.Path(sys.argv[0]).name, sys.argv[1:]
def event(value):
    with (root / 'trace').open('a') as output: output.write(value + '\n')
def fail(stage, url=''):
    marker = root / 'failed'
    if os.environ['FAIL_STAGE'] == stage and (stage == 'timings download' or not marker.exists()):
        marker.touch()
        if url:
            from urllib.parse import urlsplit
            parsed = urlsplit(url)
            print('curl: request failed for ' + parsed.path + '?' + parsed.query, file=sys.stderr)
            print('403', end='')
        sys.exit(7)
if name == 'curl' and any(argument.startswith('http://169.254.169.254/') for argument in args):
    sys.exit(22)
event(name)
if name == 'curl':
    import json, shutil, signal
    config = pathlib.Path(args[args.index('--config') + 1])
    assert config.stat().st_mode & 0o077 == 0
    url = json.loads(config.read_text().partition('= ')[2])
    assert all(url not in word for word in args)
    destination = url.partition('?')[0]
    if destination.endswith('/gate.log') and os.environ['FAIL_STAGE'] == 'shell log signal':
        marker = root / 'signaled'
        if not marker.exists():
            marker.touch()
            os.kill(os.getpid(), signal.SIGTERM)
    retries = int(args[args.index('--retry') + 1]) if '--retry' in args else 0
    if retries:
        assert retries == 2, args
        assert '--retry-all-errors' in args, args
        assert args[args.index('--retry-delay') + 1] == '1', args
    else:
        assert destination.endswith('/gate.log'), args
        assert '--retry-all-errors' not in args and '--retry-delay' not in args, args
    assert args[args.index('--max-time') + 1] == ('30' if '-X' in args else '60'), args
    assert args[args.index('--write-out') + 1] == '%{http_code}'
    if destination.endswith('/result.json'):
        fail('result upload', url)
        if os.environ['FAIL_STAGE'] == 'transient result upload':
            event('result upload failed')
            if not retries:
                sys.exit(7)
            event('result upload retried')
    if '-X' not in args:
        fail('tools ready', url)
        if destination.endswith('/attempt.json'):
            fail('paired request download', url)
        if destination.endswith('/snapshot.bundle'):
            fail('source download', url)
        output = args[args.index('-o') + 1]
        if destination.endswith('/module_seconds.json'):
            fail('timings download', url)
            marker = root / 'failed'
            timing_outage = os.environ['FAIL_STAGE'] == 'overlap timing 503' and not marker.exists()
            if timing_outage:
                marker.touch()
                event('module seconds HTTP 503')
            else:
                event('download module seconds')
                pathlib.Path(output).write_text('{"fixture/test_one.py": 17.0}')
            if os.environ['FAIL_STAGE'] == 'overlap' or timing_outage:
                # Release the source fetch after the early transfer has an outcome.
                with (root / 'clone-release').open('w') as release:
                    release.write('go\n')
            if timing_outage:
                print('503', end='')
                sys.exit(22)
        elif destination.startswith('file://'):
            from urllib.parse import unquote, urlsplit
            event('read local module seconds')
            shutil.copyfile(unquote(urlsplit(destination).path), output)
        else:
            shutil.copyfile(root / ('source.py' if destination.endswith('.guest.py') else 'request.json'), output)
    else:
        if '--upload-file' in args:
            source = args[args.index('--upload-file') + 1]
            assert source == '/proc/self/fd/0', args
            body = pathlib.Path(source).read_text()
        else:
            source = args[args.index('--data-binary') + 1]
            if destination.endswith('/result.json') and os.environ['EXPECT_GZIP'] == '1':
                import gzip
                assert source == '@-'
                body = gzip.decompress(sys.stdin.buffer.read()).decode()
            else:
                body = sys.stdin.read() if source == '@-' else pathlib.Path(source[1:]).read_text()
        if destination.endswith('/boot-error.json') and os.environ['FAIL_STAGE'] == 'source rejection upload':
            box = root / 'box'
            assert json.loads(body)['error'] in (box / 'gate.log').read_text()
            if not (root / 'failed').exists():
                event('source rejection upload failed')
                fail('source rejection upload', url)
        if destination.endswith(('/boot-error.json', '/result.json')) or 'Cloud gate: uploading' in body:
            if os.environ['FAIL_STAGE'] in ('overlap bwrap unavailable', 'overlap version start', 'overlap signal'):
                pid = (root / 'clone-pid').read_text().strip()
                assert not pathlib.Path('/proc', pid).exists(), 'The copy is still present during a failure upload'
        if destination.endswith('/gate.log') and 'Cloud gate: uploading' in body:
            fail('final log upload', url)
        if destination.endswith('/result.json') and 'result_put_started_at' in json.loads(body):
            import time
            assert json.loads(body)['result_put_started_at'] <= time.time()
        event('upload result' if destination.endswith(('result.json', 'boot-error.json')) else 'upload log')
        with (root / 'uploads').open('a') as output:
            output.write(json.dumps({'destination': destination, 'body': body, 'retries': retries}) + '\n')
    print('200', end='')
elif name == 'runuser':
    command = args[args.index('--') + 1:]
    command = ['HOME=' + str(root / 'home') if word.startswith('HOME=') else word for word in command]
    os.execvp(command[0], command)
'''
                for name in ('runuser', 'curl'):
                    command = tools / name
                    _ = command.write_text(stub)
                    command.chmod(0o700)
                # The other stubs are shell scripts: the boot calls them often, and a shell start costs
                # about 2 ms, a Python start about 18 ms. Each one writes the same trace line first.
                def fail_at(stage: str) -> str:
                    return (f'if [ "$FAIL_STAGE" = {shlex.quote(stage)} ] && [ ! -e "$FIXTURE/failed" ]; then\n'
                            + '    : > "$FIXTURE/failed"\n    exit 7\nfi\n')
                def expect(*words: str) -> str:
                    return (f'if [ "$*" != {shlex.quote(" ".join(words))} ] || [ "$#" != {len(words)} ]; then\n'
                            + '    printf "unexpected arguments: %s\\n" "$*" >&2\n    exit 1\nfi\n')
                clone_rendezvous = f'''case "$FAIL_STAGE" in
    '')
        # The guest does not wait for the browser read, so the clone waits for its log line.
        until grep -q ' browser files read: ' "$FIXTURE/box/boot.log"; do sleep 0.01; done ;;
    overlap*)
        printf '%s\\n' "$$" > "$FIXTURE/clone-started"
        if [ "$FAIL_STAGE" = 'overlap copy exited' ]; then kill -KILL "$PPID"; exit 1; fi
        case "$FAIL_STAGE" in
            overlap|"overlap timing 503") ;;
            *) bash -c 'read -r -t {TEST_HANG_GUARD_SECS} reply' < "$FIXTURE/clone-release" || exit 1 ;;
        esac ;;
esac
'''
                shell_stubs = {
                    'nix': ('path_info=0\nafter=0\nfor word in "$@"; do\n'
                            + '    if [ "$path_info" = 1 ]; then after=1; fi\n'
                            + '    if [ "$word" = path-info ]; then path_info=1; fi\ndone\n'
                            + 'if [ "$path_info" = 1 ]; then\n'
                            + '    if [ "$after" = 0 ]; then\n'
                            + '        printf "unexpected arguments: %s\\n" "$*" >&2\n        exit 1\n    fi\n'
                            + '    mkdir -p "$FIXTURE/font-package/share/fonts"\n'
                            + '    echo "$FIXTURE/font-package"\n    echo "$FIXTURE/tool-package"\n    exit 0\nfi\n'
                            + 'echo nix >> "$FIXTURE/trace"\n'
                            + 'while [ "$#" -gt 0 ] && [ "$1" != --command ]; do shift; done\n'
                            + 'if [ "$#" = 0 ]; then\n    echo "nix: no --command word" >&2\n    exit 1\nfi\nshift\n'
                            + 'echo "tools shell" >> "$FIXTURE/trace"\n'
                            + 'if [ "$FAIL_STAGE" = nix ]; then\n    exit 7\nfi\n'
                            + fail_at('tools shell') + 'exec "$@"\n'),
                    'git': ('for last in "$@"; do :; done\n'
                            + 'if [ "$1" = clone ]; then\n'
                            + '    grep -q "^box_start cpu_work_all_s=[0-9]" "$FIXTURE/box/boot.log" || exit 1\n'
                            + ''.join('    ' + line + '\n' for line in fail_at('source ready').splitlines())
                            + clone_rendezvous
                            + '    echo "clone $2" >> "$FIXTURE/trace"\n'
                            + '    echo "Cloning the fixture repository."\n'
                            # The cp on the fixture PATH is a stub, so the clone names the host cp.
                            + f'    {shlex.quote(shutil.which("cp") or "cp")} -RL "$FIXTURE/repo" "$last"\n    exit\nfi\n'
                            + 'for word in "$@"; do\n'
                            + '    if [ "$word" = fetch ]; then\n'
                            + f'''        case "$FAIL_STAGE" in
            overlap|"overlap timing 503")
                bash -c 'read -r -t {TEST_HANG_GUARD_SECS} reply' < "$FIXTURE/clone-release" || exit 1 ;;
        esac
'''
                            + '        echo "fetch $last" >> "$FIXTURE/trace"\n        exit\n    fi\ndone\n'
                            + 'for word in "$@"; do\n'
                            + '    if [ "$word" = rev-parse ]; then\n'
                            + '        echo "tree $last" >> "$FIXTURE/trace"\n'
                            + '        echo cccccccccccccccccccccccccccccccccccccccc\n        exit\n    fi\ndone\n'
                            + 'case "$1" in\n'
                            + '    -C) shift 2; echo "$*" >> "$FIXTURE/trace";\n'
                            + '        if [ "$1" = remote ] && [ "$FAIL_STAGE" = overlap ]; then\n'
                            + '            ! grep -q "stage=source ready" "$FIXTURE/box/boot.log" || exit 1\n'
                            + '        fi ;;\nesac\n'),
                    'mount': ('case "$FAIL_STAGE" in\n    overlap*) '
                              + f'''bash -c 'read -r -t {TEST_HANG_GUARD_SECS} pid && echo "$pid"' '''
                              + '< "$FIXTURE/clone-started" > "$FIXTURE/clone-pid" || exit 1 ;;\nesac\n'
                              + 'if [ "$FAIL_STAGE" = "overlap signal" ]; then\n'
                              + '    read -r pid command state parent rest < "/proc/$PPID/stat"\n'
                              + '    kill -TERM "$parent"\nfi\n'),
                    'bwrap': (expect('--ro-bind', '/', '/', 'true') + fail_at('bwrap unavailable')
                              + fail_at('overlap bwrap unavailable')),
                    'ps': ('for word in "$@"; do\n    if [ "$word" = etimes,pcpu,rss,args ]; then\n'
                           + "        printf '1 0.0 0 fixture-process\\n1 0.0 0 transfer-wrapper %s\\n' \"$FIXTURE_SIGNED_LINK\"\n"
                           + '        break\n    fi\ndone\n'),
                    'id': '[ -e "$FIXTURE/user" ] || exit 1\necho 1000\n',
                    'useradd': ': > "$FIXTURE/user"\n',
                    'loginctl': fail_at('boot') + fail_at('boot error record') + fail_at('boot error write'),
                    'shutdown': expect('-h', 'now') + 'echo "shutdown -h now" >> "$FIXTURE/trace"\n',
                    # The boot links each tool of each Nix store folder on PATH.
                    **dict.fromkeys(('systemd-run', 'chown', 'ln', 'install'), ''),
                    'cp': 'case "$1" in */image-profile/fonts.conf) exec '
                          + shlex.quote(shutil.which('cp') or 'cp') + ' "$@" ;; esac\n',
                    **dict.fromkeys(('cargo', 'rustc', 'rustdoc', 'rustup', 'cargo-nextest', 'uv', 'sqlite3'),
                                    'echo fixture-version\n'),
                }
                for name, body in shell_stubs.items():
                    command = tools / name
                    # The nix stub notes its call itself: a path-info call writes no trace line.
                    # The ln line keeps its words, so the test can see each tool that the loop links.
                    note = {'nix': '', 'ln': 'echo "ln $*" >> "$FIXTURE/trace"\n'}.get(
                        name, f'echo {name} >> "$FIXTURE/trace"\n')
                    _ = command.write_text('#!/bin/sh\n' + note + body)
                    command.chmod(0o700)
                if failure == 'overlap version start':
                    _ = (tools / 'cargo').write_text('#!/no-such-fixture-interpreter\n')
                (tools / 'python3').symlink_to(sys.executable)
                if failure:
                    # A read of this pipe never ends. The guest must not wait for the background browser read.
                    os.mkfifo(tools / 'chromium', 0o700)
                else:
                    browser = root / 'unwrapped/libexec/chromium'
                    browser.mkdir(parents=True)
                    for name in ('chromium', 'resources.pak', 'icudtl.dat'):
                        _ = (browser / name).write_text('fixture')
                    _ = (tools / 'chromium').write_text(f'#!/bin/sh\nexec "{browser}/chromium" "$@"\n')
                    (tools / 'chromium').chmod(0o700)
                links = {'production': 'true', 'gate_time_limit_s': '2.5', 'expires': '1800000000', 'step': 'size', 'region': 'us-west-2',
                         'attempt': 'attempt', 'commit': 'a' * 40, 'tree': 'c' * 40, 'mode': mode.value,
                         'origin': 'https://example.invalid/repo.git', 'guest': 'https://fixture.invalid/requests/attempt.guest.py',
                         'source': 'https://fixture.invalid/source/snapshot.bundle',
                         'request': 'https://fixture.invalid/requests/attempt.json',
                         'log': 'https://fixture.invalid/artifacts/attempt/gate.log',
                         'result': 'https://fixture.invalid/artifacts/attempt/result.json',
                         'boot_error': 'https://fixture.invalid/artifacts/attempt/boot-error.json'}
                if compressed:
                    links['transfer_version'] = '2'
                if failure == 'paired request download':
                    links['paired'] = 'true'
                if failure == 'transient result upload' or deadline_stop == 'request lifetime':
                    # With no history limit and a near box expiry, the box life less the result margin sets the limit.
                    del links['gate_time_limit_s']
                    links['expires'] = str(int(time.time()) + 90)
                if failure in ('overlap', 'overlap timing 503', 'timings download'):
                    links['module_seconds'] = 'https://fixture.invalid/artifacts/attempt/module_seconds.json'
                if failure == 'source rejection upload':
                    links['source_sha256'] = '0' * 64
                image_profile = root / 'image-profile'
                if image_tools:
                    links['image_tools'] = 'true'
                    (image_profile / 'bin').mkdir(parents=True)
                    font = root / 'image-font-package' / 'share/fonts'
                    _ = (image_profile / 'fonts.conf').write_text(f'<fontconfig><dir>{font}</dir></fontconfig>')
                    cargo = image_profile / 'bin/cargo'
                    _ = cargo.write_text('#!/bin/sh\nprintf "image cargo version\\n"\n')
                    cargo.chmod(0o700)
                    git = image_profile / 'bin/git'
                    _ = git.write_text('#!/bin/sh\necho "image git $1" >> "$FIXTURE/trace"\nexec "$FIXTURE/bin/git" "$@"\n')
                    git.chmod(0o700)
                session_token = '&token=' + 'a' * 900 if failure == 'overlap' else ''
                signed = {key: value + '?key=' + key + '&signature=' + TRANSFER_MARKER + session_token
                          if key != 'origin' and value.startswith('https://') else value for key, value in links.items()}
                with (mock.patch.object(gate_box, 'GUEST', guest),
                      mock.patch.dict(os.environ, {'CONF_DIR': str(ROOT / 'config')})):
                    script = gate_box.user_data(signed, 'f' * 40, 20, 5, 1800)
                packed, boot = unpack_boot_script(script)
                boot = boot.replace('4_500_000', '1')
                # The stub mount binds no profile, so the stub folder takes the place of the linked system profile.
                profile_path = 'export PATH="/run/current-system/sw/bin:$tool_path:$PATH"'
                self.assertIn(profile_path, boot)
                fixture_profile = f'{image_profile}/bin:{tools}' if image_tools else str(tools)
                boot = boot.replace(profile_path, f'export PATH="{fixture_profile}:$tool_path:$PATH"')
                if image_tools:
                    boot = boot.replace('/etc/gate-tools/profile', str(image_profile))
                if failure == 'boot error record':
                    boot = boot.replace('"error":"%s (exit %s)"', '"error":"%s (exit %s)","detail":"%s"')
                    boot = boot.replace('"$message" "$status" > "$file"',
                                            '"$message" "$status" "$FIXTURE_SIGNED_LINK" > "$file"')
                boot_sequence = boot.split('trap boot_failed EXIT\n', 1)[1]
                periodic = boot_sequence.index('push_logs &')
                self.assertLess(boot_sequence.index("gate_curl 'PUT log'"), periodic)
                self.assertLess(periodic, boot_sequence.index('stage=tool preparation'))
                if image_tools:
                    self.assertNotIn('#awscli2', boot)
                else:
                    session = trial_tests.boot_session(boot)
                    self.assertNotIn('push_logs &', session)
                    lock = 'flock -x "$box_dir/upload.lock" python3 -I -c '
                    self.assertLess(session.index('stage=tools ready'), session.index(lock))
                    self.assertLess(session.index(lock), session.index('log_box_cpu_work(Path'))
                    self.assertLess(session.index('log_box_cpu_work(Path'), session.index("gate_curl 'GET guest'"))
                    self.assertIn('exec 9>> "$box_dir/upload.lock"', boot_sequence)
                    self.assertIn('flock -x 9 || continue', boot_sequence)
                    self.assertIn('github:NixOS/nixpkgs/' + 'f' * 40 + '#awscli2', boot)
                self.assertNotIn('instance-id', boot)
                script = script.replace(packed, base64.b64encode(gzip.compress(boot.encode(), mtime=0)).decode()) if packed else boot
                boot_script = root / 'boot.sh'
                _ = boot_script.write_text(script)
                environment = dict(os.environ)
                # The guest selects the candidate checkout after the clone. Load only the guard before that step.
                startup = root / 'startup'
                startup.mkdir()
                guard = ROOT / 'scripts/lib/python_startup/message_guard_test_support.py'
                _ = (startup / 'sitecustomize.py').write_text(
                    'import runpy\ntry:\n'
                    + f'    runpy.run_path({str(guard)!r})["install"]()\n'
                    + 'except Exception as error:\n    raise SystemExit(str(error)) from error\n')
                environment['PYTHONPATH'] = str(startup)
                # A Nix store folder on PATH, as the AWS box has, makes the boot link each of its tools.
                # The bash folder holds few tools, so the loop runs with few links.
                bash_tools = Path(os.path.realpath(shutil.which('bash') or '/')).parent
                store_tools = [bash_tools] if bash_tools.is_relative_to('/nix/store') else []
                # The host store folders on PATH become one folder of links outside the store. The boot
                # still finds each host tool, and the link loop sees the same one store folder on each machine.
                host_tools = root / 'host-tools'
                host_tools.mkdir()
                inherited_path: list[str] = []
                for entry in os.environ['PATH'].split(os.pathsep):
                    if not entry.startswith('/nix/store/'):
                        inherited_path.append(entry)
                        continue
                    if str(host_tools) not in inherited_path:
                        inherited_path.append(str(host_tools))
                    for tool in Path(entry).iterdir() if Path(entry).is_dir() else ():
                        link = host_tools / tool.name
                        if not link.is_symlink():
                            link.symlink_to(tool)
                reply = subprocess.run(['bash', '-x', str(boot_script)], text=True, capture_output=True, check=False,
                    timeout=TEST_HANG_GUARD_SECS, cwd=root, env={**environment, 'FIXTURE': str(root),
                    'EXPECT_GZIP': '1' if compressed else '0',
                    'GATE_BOX_DIR': str(box), 'FAIL_STAGE': failure, 'FIXTURE_SIGNED_LINK': signed['log'],
                    'PATH': os.pathsep.join([str(tools), *inherited_path, *map(str, store_tools[:1])])})
                log = (box / 'boot.log').read_text()
                uploaded = (root / 'uploads').read_text()
                for output in (log, reply.stdout, reply.stderr, uploaded):
                    self.assertFalse(TRANSFER_MARKER in output, 'A transfer record contains a signed URL')
                self.assertTrue('fixture-process' in uploaded, 'The transfer omitted the process snapshot')
                uploads = [ledger.mapping(cast(object, json.loads(line))) for line in uploaded.splitlines()]
                results = [ledger.mapping(cast(object, json.loads(ledger.text(row, 'body'))))
                           for row in uploads if ledger.text(row, 'destination').endswith(('/result.json', '/boot-error.json'))]
                trace = (root / 'trace').read_text().splitlines()
                self.assertEqual(' browser files read: 0 MiB in ' in log, failure == '')
                if failure == '' and not candidate_change:
                    self.assertIn('box_start cpu_ticks=', ledger.text(uploads[0], 'body'))
                    final_log = next(ledger.text(row, 'body') for row in reversed(uploads)
                                     if ledger.text(row, 'destination') == links['log'])
                    self.assertIn('box_start ami_hash=unavailable', final_log)
                    self.assertIn('box_start cpu_work_one_s=', final_log)
                    self.assertIn('box_start cpu_work_all_s=', final_log)
                    self.assertIn('box_start cpu_work_load_before=', final_log)
                    self.assertIn('box_start cpu_work_load_after=', final_log)
                    self.assertIn('box_end cpu_ticks=', final_log)
                    self.assertIn('\nCloud gate: uploading\n\nUTC: ', final_log)
                    self.assertIn('box_end swap_total_kib=', final_log)
                if image_tools:
                    self.assertNotIn('nix', trace)
                    self.assertNotIn('tools shell', trace)
                    self.assertLess(trace.index('upload log'), trace.index('bwrap'))
                    self.assertEqual((box / 'fonts.conf').read_text(), (image_profile / 'fonts.conf').read_text())
                elif failure == '' and not candidate_change:
                    linked = [path for folder in store_tools for path in folder.iterdir() if os.access(path, os.X_OK)]
                    made = {line.split()[2] for line in trace if line.startswith('ln -sf ')}
                    self.assertLessEqual({str(path) for path in linked}, made)
                    fonts = (box / 'fonts.conf').read_text()
                    self.assertIn(f'<dir>{root}/font-package/share/fonts</dir>', fonts)
                    self.assertNotIn('tool-package', fonts)
                    self.assertIn('<include ignore_missing="yes">/etc/fonts/fonts.conf</include>', fonts)
                if failure == 'boot error write':
                    self.assertIn('boot-error.json:', log)
                    self.assertIn('shutdown -h now', trace)
                    self.assertEqual(reply.returncode, 7, log + reply.stderr)
                    self.assertEqual(results, [])
                    continue
                self.assertTrue(results, log + reply.stderr)
                passed = failure in ('', 'final log upload', 'shell log signal', 'transient result upload',
                                     'overlap', 'overlap timing 503', 'saved guest', 'old summary')
                expected_error = not passed or candidate_change in ('missing', 'old transfer')
                verdict = 'error' if expected_error else 'fail' if deadline_stop else 'pass'
                self.assertEqual(results[-1]['verdict'], verdict,
                                 log + '\n' + str(results[-1].get('error', '')))
                if failure == 'tests start':
                    self.assertIn('fixture tests start failure', ledger.text(results[-1], 'error'))
                    self.assertEqual(tuple(results[-1][key] for key in ('attempt', 'commit', 'tree')),
                                     tuple(links[key] for key in ('attempt', 'commit', 'tree')))
                if failure == 'source rejection upload':
                    rejection = boot_errors[failure]
                    self.assertEqual(reply.returncode, 1, log + reply.stderr)
                    self.assertIn('source rejection upload failed', trace)
                    self.assertIn(rejection, (box / 'gate.log').read_text())
                    self.assertIn(rejection, ledger.text(uploads[-2], 'body'))
                    self.assertNotIn('stage=tests start', log)
                    self.assertNotIn('stage=result upload', log)
                    self.assertEqual(len(results), 1)
                    self.assertFalse(any(row['destination'] == links['result'] for row in uploads))
                if candidate_change == 'old transfer':
                    error = ledger.text(results[-1], 'error')
                    self.assertIn('CalledProcessError', error)
                    self.assertIn('[URL removed]', error)
                    self.assertFalse(links['source'] in error)
                    self.assertIn('Older upload failed for', ledger.text(results[-1], 'log_error'))
                    self.assertTrue('Older transfer log:' in uploaded)
                    self.assertFalse(TRANSFER_MARKER in (box / 'gate.log').read_text().split('Traceback')[-1])
                if candidate_change == 'missing':
                    self.assertEqual(results[-1]['error'], 'candidate predates guest entry point')
                    refusals = [row for row in uploads if row['destination'] == links['boot_error']]
                    self.assertEqual(len(refusals), 1)
                    self.assertEqual(json.loads(ledger.text(refusals[0], 'body'))['error'],
                                     'candidate predates guest entry point')
                    self.assertNotIn('stage=tests start', log)
                    self.assertFalse(any(row['destination'] == links['result'] for row in uploads))
                if failure == 'shell log signal':
                    self.assertTrue((root / 'signaled').exists())
                    self.assertIn('PUT log failed (curl exit 143, HTTP 000)', log)
                elif not passed:
                    self.assertIn('error', results[-1])
                if failure in ('source download', 'timings download', 'final log upload'):
                    field = 'log_error' if failure == 'final log upload' else 'error'
                    stage = {'source download': 'GET source', 'timings download': 'GET module_seconds',
                             'final log upload': 'PUT log'}[failure]
                    detail = ledger.text(results[-1], field)
                    self.assertIn(f'{stage} failed (curl exit 7, HTTP 403)', detail)
                    self.assertNotIn('CalledProcessError', detail)
                if failure in ('bwrap unavailable', 'overlap bwrap unavailable', 'result upload'):
                    self.assertEqual(reply.returncode, 1, log + reply.stderr)
                    self.assertIn('shutdown -h now', trace)
                    self.assertLess(trace.index('upload result'), trace.index('shutdown -h now'))
                if failure in boot_errors or failure == 'overlap signal':
                    if failure in boot_errors:
                        self.assertEqual(results[-1]['error'], boot_errors[failure], log)
                    if failure == 'boot error record':
                        self.assertTrue(TRANSFER_MARKER in (box / 'boot-error.json').read_text())
                        self.assertEqual(results[-1]['detail'], '[URL removed]')
                    self.assertIn('stage=boot', ledger.text(uploads[0], 'body'))
                    self.assertEqual([row['destination'] for row in uploads[-2:]],
                                     [links['log'], links['boot_error']])
                    self.assertEqual([row['retries'] for row in uploads], [2] * (len(uploads) - 2) + [0, 2])
                    if failure == 'result upload':
                        self.assertIn('Traceback', ledger.text(uploads[-2], 'body'))
                    if failure == 'paired request download':
                        self.assertIn('GET request failed (curl exit 7, HTTP 403)', log)
                    if failure in ('bwrap unavailable', 'overlap bwrap unavailable'):
                        self.assertIn('stage=bwrap unavailable: bwrap or unprivileged user namespaces do not work for gate-trial',
                                      ledger.text(uploads[-2], 'body'))
                        self.assertNotIn('stage=tools checked', log)
                        self.assertNotIn('stage=tests start', log)
                else:
                    self.assertTrue(all(row['retries'] == 2 for row in uploads))
                if failure == 'overlap signal':
                    self.assertEqual(reply.returncode, 143, log + reply.stderr)
                    self.assertIn('exit 143', ledger.text(results[-1], 'error'))
                if failure == 'overlap version start':
                    self.assertIn('FileNotFoundError', ledger.text(results[-1], 'error'))
                    self.assertNotIn('stage=tools checked', log)
                if failure == 'overlap copy exited':
                    self.assertEqual(results[-1]['error'], 'The source copy exited with status -9')
                if failure in ('overlap bwrap unavailable', 'overlap version start', 'overlap signal'):
                    pid = int((root / 'clone-pid').read_text())
                    try:
                        stopped = process_fields(pid)[0] in ('Z', 'X')
                    except FileNotFoundError:
                        stopped = True
                    self.assertTrue(stopped, f'The source clone {pid} still runs after bwrap failed')
                    self.assertNotIn('stage=source ready', log)
                if (failure in ('', 'overlap', 'overlap timing 503', 'saved guest', 'old summary', 'transient result upload')
                        and candidate_change not in ('missing', 'old transfer')):
                    limit = float((root / 'received-limit').read_text())
                    if 'gate_time_limit_s' not in links:
                        self.assertGreater(limit, 0)
                        self.assertLessEqual(limit, 30)
                    else:
                        self.assertEqual(limit, 2.5)
                    self.assertEqual((root / 'received-mode').read_text(), mode.value)
                    self.assertEqual((root / 'received-location').read_text(), 'box /fixture/gate-root')
                    self.assertEqual((root / 'received-memory-stop').read_text(), '5.5')
                    recording = mode is gate.SuiteMode.GATE
                    self.assertEqual((root / 'received-record').read_text(), '1' if recording else '')
                    self.assertEqual('used reads: recorded for 0 of 0 modules' in (box / 'gate.log').read_text(), recording)
                    # The box gives the requested type dirs and type checker to its own install step.
                    self.assertEqual((root / 'received-types').read_text(), 'scripts basedpyright==1.39.10')
                    self.assertEqual(reply.returncode, 0, log + reply.stderr)
                    result = results[-1]
                    self.assertGreaterEqual(float(str(result['nix_ready_at'])), int(str(result['user_data_started_at'])))
                    self.assertGreater(int(str(result['user_data_started_at'])), int(str(result['kernel_boot_at'])))
                    self.assertNotIn('source_ready_at', result)
                    steps = ('source_clone', 'source_bundle_get', 'source_bundle_fetch', 'source_checkout', 'source_tree_check')
                    if failure == 'old summary':
                        self.assertNotIn('result_summary_started_at', result)
                        self.assertNotIn('result_summary_finished_at', result)
                    else:
                        steps += ('result_summary',)
                    steps += ('log_collection', 'log_put')
                    times = [float(str(result[f'{step}_{bound}_at'])) for step in steps for bound in ('started', 'finished')]
                    times.append(float(str(result['result_put_started_at'])))
                    self.assertEqual(times, sorted(times))
                    if failure == 'saved guest':
                        self.assertGreaterEqual(float(str(result['source_clone_started_at'])), float(str(result['nix_ready_at'])))
                    if failure == 'overlap':
                        self.assertLess(float(str(result['source_clone_started_at'])), float(str(result['nix_ready_at'])))
                        checks = ['clone ' + links['origin'], 'fetch ' + links['commit'],
                                  'update-ref refs/remotes/origin/main ' + 'b' * 40,
                                  'checkout --detach ' + links['commit'], 'tree HEAD^{tree}',
                                  'remote set-url origin ' + links['origin']]
                        self.assertEqual([entry for entry in trace if entry in checks], checks)
                        self.assertLess(trace.index('download module seconds'), trace.index('fetch ' + links['commit']))
                        self.assertLess(trace.index('fetch ' + links['commit']), trace.index('read local module seconds'))
                        self.assertEqual(trace.count('download module seconds'), 1)
                        self.assertEqual((root / 'received-timings').read_text(), "{'fixture/test_one.py': 17.0}")
                    if failure == 'overlap timing 503':
                        self.assertEqual([event for event in trace if 'module seconds' in event
                                          or event in ('fetch ' + links['commit'], 'remote set-url origin ' + links['origin'])],
                                         ['module seconds HTTP 503', 'fetch ' + links['commit'],
                                          'remote set-url origin ' + links['origin'], 'download module seconds'])
                        self.assertEqual((root / 'received-timings').read_text(), "{'fixture/test_one.py': 17.0}")
                    self.assertEqual(list(ledger.mapping(results[-1]['tools'])),
                                     ['git', 'python3', 'cargo', 'rustc', 'rustdoc', 'rustup',
                                      'cargo-nextest', 'uv', 'sqlite3', 'python_sqlite'])
                    lines = [line for line in log.splitlines() if ' stage=' in line]
                    self.assertEqual([line.split(' stage=', 1)[1] for line in lines], stages)
                    for line in lines:
                        self.assertRegex(line, r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ stage=')
                    self.assertIn('shutdown -h now', trace)
                    self.assertLess(trace.index('upload result'), trace.index('shutdown -h now'))
                    if failure == 'transient result upload':
                        self.assertEqual([event for event in trace if event.startswith('result upload ')],
                                         ['result upload failed', 'result upload retried'])
                        self.assertEqual([row['destination'] for row in uploads if row['destination'] == links['result']],
                                         [links['result']])
                    self.assertIn('fetch ' + links['commit'], trace)
                    record = ledger.mapping(results[-1]['record'])
                    self.assertEqual(record['head'], 'e' * 40)
                    self.assertTrue(record['dirty'])
                    self.assertEqual(record['dirty_paths'], ['scripts/fixture/test_one.py'])
                    self.assertEqual(record['dirty_path_count'], 1)
                    if deadline_stop:
                        self.assertIs(result.get('history_limit_stopped'), deadline_stop == 'history limit')
                        self.assertIn(f'Gate stopped at the {deadline_stop}.\n', (box / 'gate.log').read_text())
                    if image_tools:
                        self.assertEqual(ledger.mapping(result['tools'])['cargo'], 'image cargo version')
                        self.assertIn('image git clone', trace)
                    else:
                        self.assertLess(trace.index('upload log'), trace.index('tools shell'))
                    print('Production boot stages: ' + ' -> '.join(stages))

    def test_result_sends_one_job_list_and_leaves_test_times_and_reads_to_the_record(self) -> None:
        times: gate_record.ModuleTimes = {
            "wall_s": 2.0, "cpu_s": 1.5, "tests_s": 1.0, "tests_run": 2, "failures": 0, "errors": 0, "skipped": 0,
            "tests": [{"test": "Fixture.test_slow", "s": 9.0, "status": "pass"},
                      {"test": "Fixture.test_fast", "s": 0.1, "status": "pass"}],
            "config_reads": ["config/a.conf"], "folder_scans": ["scripts/fixture"],
            "content_reads": ["scripts/fixture/data.json"]}
        job = gate.GateJobResult("fixture", "test_one.py", 0, 2, "ok", cpu_seconds=1.5, times=times,
                                 wall_clock=gate_record.WallClockSpan(10, 12))
        run = gate.GateRun((job,), 2, 3, executions=(job,))
        encoded = gate_box.encode_run(run)
        self.assertNotIn("executions", encoded)
        sent = ledger.mapping(ledger.rows(encoded, "jobs")[0]["times"])
        self.assertEqual(sent, {"wall_s": 2.0, "cpu_s": 1.5, "tests_s": 1.0, "tests_run": 2, "failures": 0,
                                "errors": 0, "skipped": 0, "tests": []})
        decoded = gate_box.decode_run(encoded)
        self.assertEqual(decoded.executions, decoded.jobs)
        self.assertTrue(decoded.passed)
        record = gate_box.completion_record(run, "attempt", "commit", "tree", "remote-host", 9, 15, "gate")
        module, = ledger.rows(record, "modules")
        self.assertEqual(module["content_reads"], ["scripts/fixture/data.json"])
        self.assertEqual(module["folder_scans"], ["scripts/fixture"])
        self.assertEqual([row["test"] for row in ledger.rows(module, "tests")], ["Fixture.test_slow"])

    def test_aws_selection_records_the_assignment(self) -> None:
        from scripts.production.gate_routes import ModuleCoverage

        job = gate.GateJobResult("fixture", "test_one.py", 0, 2, "")
        run = gate.GateRun((job,), 2, 0, coverage=ModuleCoverage.SUBSET)
        affected = gate_box.completion_record(
            run, "attempt", "commit", "tree", "remote-host", 9, 15, "test-affected")
        self.assertEqual(affected["selection"], "affected")
        self.assertEqual(affected["step"], "test-affected")
        for mode in ("test-affected", "gate"):
            with self.subTest(mode=mode):
                record = gate_box.completion_record(
                    run, "attempt", "commit", "tree", "remote-host", 9, 15, mode, split=True)
                self.assertEqual(record["selection"], "subset")

        for jobs in (16, 24, 32):
            with self.subTest(jobs=jobs), mock.patch.object(os, "cpu_count", return_value=16):
                suite = gate.GateSuiteRun((job,), 2, 0, max_jobs=jobs)
                record = gate_box.completion_record(suite, "attempt", "commit", "tree", "remote-host", 9, 15, "gate")
                self.assertEqual((record["vcpus"], record["max_jobs"]), (16, jobs))

    def test_controller_reclassifies_an_older_guest_record_before_import(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            job = gate.GateJobResult("fixture", "test_one.py", 0, 2, "")
            run = gate.GateRun((job,), 2, 0)
            keys = {"attempt": "attempt", "commit": "commit", "tree": "tree"}
            guest_record = gate_box.completion_record(run, "attempt", "commit", "tree", "remote-host", 9, 15, "gate")
            self.assertEqual(guest_record["selection"], "full")
            row: dict[str, object] = {
                **keys, "host": "remote-host", "verdict": "pass", "gate": gate_box.encode_run(run),
                "record": guest_record,
            }
            _ = (folder / "gate.log").write_text("")
            for timings in ({}, {"result_put_started_at": 15.1, "result_received_at": 16.2}):
                saved = {**row, **timings}
                cloud_gate.save(folder / "outcome.json", {"status": "complete", "result": saved})
                for mode, split, selection in (("gate", True, "subset"), ("test-affected", False, "affected")):
                    with self.subTest(mode=mode, split=split, timings=bool(timings)):
                        request: dict[str, object] = {
                            **keys, "head": "head", "mode": mode, "modules": ["scripts/fixture/test_one.py"], "split": split,
                        }
                        with (mock.patch.object(gate, "checked_git", return_value="head"),
                              mock.patch.object(cloud_gate_run, "import_record") as import_record):
                            result = cloud_gate_run.run_service(folder, folder, request, (), lambda _: 0, ledger.CostLedger(folder))
                        self.assertIsInstance(result, cloud_gate_run.CloudCompleted)
                        import_record.assert_called_once_with(folder, {**saved, "record": {**guest_record, "selection": selection}})

    def test_result_round_trip_preserves_reruns_and_test_failures(self) -> None:
        first = gate.GateJobResult('fixture', 'test_one.py', 1, 2, 'failed', cpu_seconds=1, peak_mib=3,
                                   wall_clock=gate_record.WallClockSpan(10, 12))
        second = gate.GateJobResult('fixture', 'test_one.py', 0, 1, 'passed', wall_clock=gate_record.WallClockSpan(13, 14))
        run = gate.GateRun((second,), 4, 3, executions=(first, second))
        self.assertEqual(gate_box.decode_run(gate_box.encode_run(run)), run)
        self.assertEqual([job.output for job in gate_box.execution_records(gate_box.decode_run(gate_box.encode_run(run)))],
                         ['failed', 'passed'])
        executions = gate_box.execution_records(gate_box.decode_run(gate_box.encode_run(run)))
        self.assertEqual([job.wall_clock for job in executions],
                         [gate_record.WallClockSpan(10, 12), gate_record.WallClockSpan(13, 14)])
        record = gate_box.completion_record(run, 'attempt', 'commit', 'tree', 'remote-host', 9, 15, 'gate')
        self.assertEqual((record['kind'], record['host'], record['status']), ('gate_run', 'remote-host', 0))
        self.assertEqual(len(ledger.rows(record, 'modules')), 2)
        self.assertEqual([(row['started_at'], row['ended_at']) for row in ledger.rows(record, 'modules')],
                         [('1970-01-01T00:00:10.000Z', '1970-01-01T00:00:12.000Z'),
                          ('1970-01-01T00:00:13.000Z', '1970-01-01T00:00:14.000Z')])
        with self.subTest(recorded_times=False):
            legacy = gate_box.encode_run(run)
            for key in ('jobs', 'executions'):
                for job in ledger.rows(legacy, key):
                    self.assertNotIn('wall_clock', job)
                    del job['started_at']
                    del job['ended_at']
            decoded = gate_box.decode_run(legacy)
            absent = gate_record.WallClockNotRecorded('box result has no module times')
            self.assertEqual([job.wall_clock for job in decoded.jobs], [absent])
            self.assertEqual([job.wall_clock for job in gate_box.execution_records(decoded)], [absent, absent])
            self.assertEqual(gate_box.decode_run(gate_box.encode_run(decoded)), decoded)
            legacy_record = gate_box.completion_record(
                decoded, 'legacy', 'commit', 'tree', 'remote-host', 9, 15, 'gate')
            for module in ledger.rows(legacy_record, 'modules'):
                self.assertNotIn('started_at', module)
                self.assertNotIn('ended_at', module)
        for finished in (first, second):
            for missing in ('started_at', 'ended_at'):
                with self.subTest(missing=missing, status=finished.returncode):
                    partial = gate_box.encode_run(gate.GateRun((finished,), finished.seconds, finished.peak_mib))
                    del ledger.rows(partial, 'jobs')[0][missing]
                    decoded = gate_box.decode_run(partial)
                    absent = gate_record.WallClockNotRecorded('box result has only one module time')
                    self.assertEqual(decoded.jobs[0].wall_clock, absent)
                    self.assertEqual(decoded.jobs[0].returncode, finished.returncode)
                    self.assertEqual(decoded.passed, finished.returncode == 0)
                    partial_record = gate_box.completion_record(
                        decoded, 'partial', 'commit', 'tree', 'remote-host', 9, 15, 'gate')
                    self.assertEqual(partial_record['status'], finished.returncode)
                    for module in ledger.rows(partial_record, 'modules'):
                        self.assertNotIn('started_at', module)
                        self.assertNotIn('ended_at', module)

    def test_result_without_executions_reads_the_jobs_as_executions(self) -> None:
        first = gate.GateJobResult('fixture', 'test_one.py', 1, 2, 'failed', wall_clock=gate_record.WallClockSpan(10, 12))
        second = gate.GateJobResult('fixture', 'test_one.py', 0, 1, 'passed', wall_clock=gate_record.WallClockSpan(13, 14))
        with self.subTest(form='with executions'):
            run = gate.GateRun((second,), 4, 3, executions=(first, second))
            self.assertEqual(gate_box.decode_run(gate_box.encode_run(run)), run)
        with self.subTest(form='without executions'):
            run = gate.GateRun((second,), 4, 3, executions=(second,))
            encoded = gate_box.encode_run(run)
            # The older writer encodes executions equal to jobs; the newer writer leaves them out.
            _ = encoded.pop('executions', None)
            decoded = gate_box.decode_run(encoded)
            self.assertEqual(decoded, run)
            self.assertEqual([job.output for job in gate_box.execution_records(decoded)], ['passed'])

    def test_result_rejects_missing_or_invalid_status_and_metrics(self) -> None:
        run = gate.GateRun((gate.GateJobResult('fixture', 'test_one.py', 0, 1, ''),), 1, 1)
        for field, value in (('returncode', False), ('seconds', -1), ('seconds', float('nan')), ('seconds', 10**400),
                             ('kind', 'UNKNOWN'), ('restart', 'other'),
                             ('started_at', -1), ('started_at', float('nan')),
                             ('ended_at', -1), ('ended_at', float('nan'))):
            with self.subTest(field=field, value=value):
                row = gate_box.encode_run(run)
                job = ledger.rows(row, 'jobs')[0]
                job[field] = value
                with self.assertRaises((ValueError, KeyError)):
                    _ = gate_box.decode_run(row)
        with self.assertRaises(KeyError):
            _ = gate_box.decode_run({})

    def test_log_push_line_gives_the_memory_use_and_the_guest_notes_the_gate_pid(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            meminfo = Path(folder) / 'meminfo'
            _ = meminfo.write_text('MemTotal:       131072000 kB\nMemFree:          1000 kB\nMemAvailable:   100000000 kB\n')
            used = subprocess.run(['awk', gate_box.MEMORY_USED_AWK, str(meminfo)], capture_output=True, text=True, check=True)
            pressure = Path(folder) / 'io'
            _ = pressure.write_text('some avg10=41.27 avg60=12.00 avg300=3.00 total=900\nfull avg10=30.00 avg60=9.00 avg300=2.00 total=700\n')
            waited = subprocess.run(['awk', gate_box.IO_WAIT_AWK, str(pressure)], capture_output=True, text=True, check=True)
        self.assertEqual(waited.stdout, '41.27\n')
        self.assertEqual(int(used.stdout), (131072000 - 100000000) * 1024)
        loop = gate_box.log_push_loop({}, 5)
        self.assertIn('processes=%s cpu_mhz=%s io_some_avg10=%s', loop)
        self.assertEqual(loop.count('/proc/cpuinfo'), 1)
        self.assertIn(f'"$(awk {shlex.quote(gate_box.CPU_MHZ_AWK)} /proc/cpuinfo 2>/dev/null || echo unavailable)"', loop)
        for cpuinfo, expected in (
            ('cpu MHz\t\t: 2800.500\ncpu MHz : 2600.250\n', 'min=2600.250 median=2700.375'),
            ('cpu MHz : 3100\ncpu MHz : 2500\ncpu MHz : 2700\n', 'min=2500.000 median=2700.000'),
            ('processor : 0\ncpu MHz : unknown\n', 'unavailable'),
            ('cpu MHz : 2700 invalid\n', 'unavailable'),
        ):
            with self.subTest(cpuinfo=cpuinfo):
                clock = subprocess.run(['awk', gate_box.CPU_MHZ_AWK], input=cpuinfo, capture_output=True, text=True, check=True)
                self.assertEqual(clock.stdout.strip(), expected)
        self.assertIn('io_some_avg10=%s cpu_busy_percent=%s memory_used_bytes=%s\\n', loop)
        self.assertIn(f'"$(awk {shlex.quote(gate_box.IO_WAIT_AWK)} /proc/pressure/io 2>/dev/null || echo -)"', loop)
        self.assertIn(f'"$(awk {shlex.quote(gate_box.MEMORY_USED_AWK)} /proc/meminfo)"', loop)
        self.assertIn("output.write(f'gate_pid={os.getpid()}\\n')", gate_box.CANDIDATE_GUEST)

    def test_a_production_box_writes_the_spot_notice_once(self) -> None:
        self.assertNotIn('read_spot_notice', gate_box.log_push_loop({}, 5))
        box = Path(self.enterContext(tempfile.TemporaryDirectory()))
        tools = box / 'bin'
        tools.mkdir()
        curl = tools / 'curl'
        _ = curl.write_text('#!/bin/sh\necho call >> "$box_dir/calls"\nprintf \'{"action": "terminate"}\'\n')
        curl.chmod(0o700)
        script = (f'set -eu\nbox_dir={shlex.quote(str(box))}\nexport box_dir\n' + gate_box.spot_notice_read()
                  + 'read_spot_notice\nread_spot_notice\n')
        _ = subprocess.run(['bash', '-c', script], check=True, timeout=TEST_HANG_GUARD_SECS,
                           env={**os.environ, 'PATH': f'{tools}{os.pathsep}{os.environ["PATH"]}'})
        self.assertEqual((box / 'timeline.log').read_text(), gate_box.SPOT_NOTICE_PREFIX + '{"action": "terminate"}\n')
        self.assertEqual((box / 'calls').read_text().split(), ['call', 'call'])
        self.assertIn('        read_spot_notice\n', gate_box.log_push_loop({'production': 'true'}, 5))

    def test_boot_failure_waits_for_the_log_upload_that_runs(self) -> None:
        # Before this wait, the log upload that ran at the failure lived on after the boot script ended.
        # It wrote into the box folder later, and a late log PUT could replace the final log.
        box = Path(self.enterContext(tempfile.TemporaryDirectory()))
        tools = box / 'bin'
        tools.mkdir()
        curl = tools / 'curl'
        _ = curl.write_text('#!/bin/sh\ncat > /dev/null\nprintf 200\nif [ ! -e "$box_dir/upload-pid" ]; then\n'
                            + '    echo $$ > "$box_dir/upload-pid.new"\n    mv "$box_dir/upload-pid.new" "$box_dir/upload-pid"\n'
                            + '    read -r proceed <&3 || exit 1\n    sleep 0.5\n    echo pusher >> "$box_dir/puts"\n'
                            + 'else\n    echo final >> "$box_dir/puts"\nfi\n')
        curl.chmod(0o700)
        _ = (box / 'boot.log').write_text('2026-11-29T00:00:00Z stage=boot\n')
        # Keep the log output in the boot log.
        script = (f'set -eu\nbox_dir={shlex.quote(str(box))}\nexport box_dir\nexec >> "$box_dir/boot.log" 2>&1\n'
                  + 'exec 3<&0 </dev/null\n'
                  + 'kill() { builtin kill "$@" || return; touch "$box_dir/loop-stopped"; }\n'
                  + 'safe_gate_record() {\n    cat\n}\n' + gate_box.SHELL_CURL
                  + gate_box.boot_trap('boot-error', 'boot-error', production=False)
                  + gate_box.log_push_loop({}, 0.01)
                  + 'until [ -e "$box_dir/upload-owned" ]; do sleep 0.01; done\nexit 1\n')
        process = subprocess.Popen(['bash', '-c', script], text=True, stdin=subprocess.PIPE,
                                   env={**os.environ, 'PATH': f'{tools}{os.pathsep}{os.environ["PATH"]}'})
        upload_fds: list[int] = []
        try:
            started = box / 'upload-pid'
            wait_until(started.exists, box, timeout=10)
            # Open the descriptor before the boot trap stops the upload's parent.
            if sys.platform == 'linux':
                upload_fd = open_descendant_pidfd(int(started.read_text()))
                self.addCleanup(os.close, upload_fd)
                upload_fds.append(upload_fd)
            (box / 'upload-owned').touch()
            wait_until((box / 'loop-stopped').exists, box, timeout=10)
            _ = process.communicate('proceed\n', timeout=10)
        finally:
            if process.poll() is None:
                process.kill()
                _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 1, (box / 'boot.log').read_text())
        self.assertRegex((box / 'boot.log').read_text(), r'box_end cpu_ticks=.* supervisor=unavailable')
        puts = (box / 'puts').read_text().split()
        self.assertEqual(puts[0], 'pusher')
        self.assertEqual(set(puts[1:]), {'final'})
        for upload_fd in upload_fds:
            self.assertEqual(select.select([upload_fd], [], [], 0)[0], [upload_fd],
                             "The original upload process must have exited.")


class GateResourcesTests(unittest.TestCase):
    def template(self) -> dict[str, object]:
        return ledger.mapping(cast(object, json.loads((ROOT / 'docs/plans/builds-aws/cloudformation.json').read_text())))

    def resources(self) -> dict[str, object]:
        return ledger.mapping(self.template()['Resources'])

    def test_rust_resources_remain_identical(self) -> None:
        original = subprocess.run(['git', '-C', str(ROOT), 'show', 'HEAD:docs/plans/builds-aws/cloudformation.json'],
                                  check=True, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        before = ledger.mapping(cast(object, json.loads(original.stdout)))
        current = self.template()
        # The retired builder pieces must stay removed; every other Rust resource must stay unchanged.
        retired = {'InstanceRole', 'InstanceProfile', 'SecurityGroup', 'LaunchTemplate', 'Instance', 'DataVolume',
                   'DataAttachment', 'ScalerPolicy', 'StopRole', 'BudgetStop', 'StopPolicy', 'InstanceId', 'DataVolumeId',
                   'InstanceType', 'AmiId', 'AvailabilityZone', 'SubnetId', 'RootVolumeGiB', 'DataVolumeGiB', 'DataVolumeIops',
                   'DataVolumeThroughput', 'SpotMaxPrice', 'Bootstrap', 'EnableCompute', 'ExistingDataVolumeId',
                   'ComputeEnabled', 'ExistingDataInput'}
        for section in ('Resources', 'Parameters', 'Outputs'):
            rows = ledger.mapping(current[section])
            self.assertFalse(retired & set(rows), section)
            for name, row in ledger.mapping(before[section]).items():
                if name.startswith("Gate") or name.startswith("EnableGates") or name in retired:
                    continue
                self.assertEqual(rows[name], row, (section, name))

    def test_cloud_resources_use_the_machine_name(self) -> None:
        names = {'GateBucket': 'BucketName', 'GateRole': 'RoleName', 'GateProfile': 'InstanceProfileName',
                 'GateSecurityGroup': 'GroupName', 'GateLaunchTemplate': 'LaunchTemplateName',
                 'GateExpiryRole': 'RoleName', 'GateExpiryFunction': 'FunctionName', 'GateExpirySchedule': 'Name',
                 'GateExpiryLog': 'LogGroupName'}
        for name, field in names.items():
            with self.subTest(resource=name):
                properties = ledger.mapping(ledger.mapping(self.resources()[name])['Properties'])
                suffix = '-expiry' if name in ('GateExpiryRole', 'GateExpiryFunction', 'GateExpirySchedule', 'GateExpiryLog') else ''
                prefix = '/aws/lambda/' if name == 'GateExpiryLog' else ''
                self.assertEqual(properties[field], {'Fn::Sub': prefix + 'cloud-claude-gate-${DeploymentId}' + suffix})
                if name in ('GateProfile', 'GateExpirySchedule'):
                    continue
                tags = (ledger.rows(properties, 'Tags') if name != 'GateLaunchTemplate' else
                        ledger.rows(ledger.rows(properties, 'TagSpecifications')[0], 'Tags'))
                self.assertIn({'Key': 'Workload', 'Value': 'cloud-claude-gate'}, tags)
                self.assertIn({'Key': 'Name', 'Value': 'cloud-claude-gate'}, tags)

    def test_launch_template_terminates_spot_and_deletes_its_root(self) -> None:
        resource = ledger.mapping(self.resources()['GateLaunchTemplate'])
        data = ledger.mapping(ledger.mapping(resource['Properties'])['LaunchTemplateData'])
        market = ledger.mapping(data['InstanceMarketOptions'])
        self.assertEqual(market['MarketType'], 'spot')
        options = ledger.mapping(market['SpotOptions'])
        self.assertEqual(options['SpotInstanceType'], 'one-time')
        self.assertEqual(options['InstanceInterruptionBehavior'], 'terminate')
        self.assertEqual(data['InstanceInitiatedShutdownBehavior'], 'terminate')
        self.assertIs(ledger.mapping(ledger.rows(data, 'BlockDeviceMappings')[0]['Ebs'])['DeleteOnTermination'], True)
        bucket = ledger.mapping(ledger.mapping(self.resources()['GateBucket'])['Properties'])
        rules = ledger.rows(ledger.mapping(bucket['LifecycleConfiguration']), 'Rules')
        self.assertEqual(rules[0]['ExpirationInDays'], {'Ref': 'GateArtifactDays'})

    def test_scaler_grants_have_workload_and_resource_scopes(self) -> None:
        resources = self.resources()
        properties = ledger.mapping(ledger.mapping(resources['GateScalerPolicy'])['Properties'])
        everything = ledger.rows(ledger.mapping(properties['PolicyDocument']), 'Statement')
        # The regional image grant exists only when another gate region has an image.
        regional_images = [row for row in everything if 'Fn::If' in row]
        self.assertEqual([cast(list[object], row['Fn::If'])[0] for row in regional_images], ['GateHasRegionImages'])
        statements = [row for row in everything if 'Fn::If' not in row]
        by_action = {str(row['Action']): row for row in statements}
        self.assertEqual(properties['Users'], [{'Ref': 'ScalerUser'}])
        terminate = by_action[str(['ec2:TerminateInstances'])]
        self.assertEqual(ledger.mapping(ledger.mapping(terminate['Condition'])['StringEquals']), {
            'ec2:ResourceTag/GateDeployment': {'Ref': 'DeploymentId'}, 'ec2:ResourceTag/Workload': 'cloud-claude-gate'})
        role = by_action[str(['iam:PassRole'])]
        self.assertEqual(role['Resource'], {'Fn::GetAtt': ['GateRole', 'Arn']})
        self.assertEqual(role['Condition'], {'StringEquals': {'iam:PassedToService': 'ec2.amazonaws.com'}})
        for row in statements:
            if row['Resource'] == '*':
                self.assertIn(row['Action'], (['ec2:DescribeInstances'], ['ce:GetCostAndUsage']))
        launches = [row for row in statements if row['Action'] == ['ec2:RunInstances']]
        self.assertEqual(len(launches), 6)
        tagged = next(row for row in launches if 'security-group/*' in json.dumps(row['Resource']))
        self.assertEqual(ledger.mapping(ledger.mapping(tagged['Condition'])['StringEquals']), {
            'aws:ResourceTag/GateDeployment': {'Ref': 'DeploymentId'}, 'aws:ResourceTag/Workload': 'cloud-claude-gate'})
        subnet = next(row for row in launches if 'subnet/*' in json.dumps(row['Resource']))
        self.assertEqual(subnet['Condition'], {'ArnEquals': {'ec2:Vpc': {'Ref': 'GateVpcs'}}})
        instance = next(row for row in launches if 'instance/*' in json.dumps(row['Resource']))
        condition = ledger.mapping(instance['Condition'])
        self.assertEqual(ledger.mapping(condition['StringEquals'])['ec2:InstanceType'], {'Ref': 'GateInstanceTypes'})
        self.assertEqual(ledger.mapping(condition['StringEquals'])['ec2:InstanceMarketType'], 'spot')
        self.assertIn('ec2:InstanceProfile', ledger.mapping(condition['ArnEquals']))
        self.assertIn({'Fn::Sub': '${GateBucket.Arn}/artifacts/*'},
                      ledger.rows(by_action[str(['s3:PutObject'])], 'Resource'))
        self.assertEqual(ledger.rows(by_action[str(['s3:GetObject'])], 'Resource'), (
            {'Fn::Sub': '${GateBucket.Arn}/artifacts/*'}, {'Fn::Sub': '${GateBucket.Arn}/source/*'},
            {'Fn::Sub': '${GateBucket.Arn}/requests/*'}))

        image_policy = ledger.mapping(resources['GateImageReadScalerPolicy'])
        self.assertEqual(image_policy['Type'], 'AWS::IAM::ManagedPolicy')
        self.assertEqual(image_policy['Condition'], 'Gates')
        image_properties = ledger.mapping(image_policy['Properties'])
        self.assertEqual(image_properties['Users'], [{'Ref': 'ScalerUser'}])
        self.assertEqual(ledger.rows(ledger.mapping(image_properties['PolicyDocument']), 'Statement'), ({
            'Effect': 'Allow', 'Action': ['ec2:DescribeImages', 'ec2:DescribeSnapshots'], 'Resource': '*',
            'Condition': {'StringEquals': {'aws:RequestedRegion': {'Ref': 'GateImageReadRegions'}}},
        },))

    def test_guest_role_has_no_object_permissions(self) -> None:
        role = ledger.mapping(ledger.mapping(self.resources()['GateRole'])['Properties'])
        self.assertNotIn('Policies', role)
        self.assertEqual(ledger.mapping(self.template()['Outputs'])['GateRoleId'],
                         {'Condition': 'Gates', 'Value': {'Fn::GetAtt': ['GateRole', 'RoleId']}})

    def test_expiry_function_finds_all_pages_and_terminates_only_expired_instances(self) -> None:
        properties = ledger.mapping(ledger.mapping(self.resources()['GateExpiryFunction'])['Properties'])
        code = ledger.text(ledger.mapping(properties['Code']), 'ZipFile')
        expired = {'InstanceId': 'expired', 'Tags': [{'Key': 'ExpiresAt', 'Value': '99'}]}
        live = {'InstanceId': 'live', 'Tags': [{'Key': 'ExpiresAt', 'Value': '101'}]}
        invalid = {'InstanceId': 'invalid', 'Tags': [{'Key': 'ExpiresAt', 'Value': 'invalid'}]}
        class ExpiryClient:
            operation: str = ''
            filters: list[dict[str, object]] = []
            terminated: list[list[str]] = []

            def get_paginator(self, operation: str) -> Self:
                self.operation = operation
                return self

            def paginate(self, *, Filters: list[dict[str, object]]) -> list[dict[str, object]]:
                self.filters = Filters
                return [{'Reservations': [{'Instances': [live]}]},
                        {'Reservations': [{'Instances': [expired, invalid]}]}]

            def terminate_instances(self, *, InstanceIds: list[str]) -> None:
                self.terminated = [*self.terminated, InstanceIds]

        client = ExpiryClient()

        def aws_client(service: str) -> ExpiryClient:
            self.assertEqual(service, 'ec2')
            return client
        namespace: dict[str, object] = {}
        with (mock.patch.dict('sys.modules', {'boto3': SimpleNamespace(client=aws_client)}),
              mock.patch.dict(os.environ, {'DEPLOYMENT': 'fixture'}), mock.patch('time.time', return_value=100)):
            exec(compile(code, '<expiry>', 'exec'), namespace)
            cast(Callable[[object, object], None], namespace['handler'])({}, None)
        self.assertEqual(client.terminated, [['expired']])
        self.assertEqual(client.operation, 'describe_instances')
        filters = client.filters
        self.assertIn({'Name': 'tag:GateDeployment', 'Values': ['fixture']}, filters)
        self.assertIn({'Name': 'tag:Workload', 'Values': ['cloud-claude-gate']}, filters)
        schedule = ledger.mapping(ledger.mapping(self.resources()['GateExpirySchedule'])['Properties'])
        self.assertIn('rate(1 minute)', json.dumps(schedule))

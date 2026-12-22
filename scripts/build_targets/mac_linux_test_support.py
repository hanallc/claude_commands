"""Shared fixtures for the Mac Linux route."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import chdir, contextmanager, redirect_stderr, redirect_stdout, suppress
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
from typing import ClassVar, Literal, cast, override
import unittest
from unittest.mock import patch
from uuid import uuid4
from scripts.build_hold.owning_session import OwningSession
from scripts.build_queue import admission_client, admission_protocol as wire, execution_identity, placement
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, GateJobNotRecorded, StepJob
from scripts.build_targets import mac_linux, target_config
from scripts.buildlog import machine_facts, store
from scripts.lib import build_folders, conf, process_group, process_start
from scripts.lib.build_copies_test_support import (
    FixedRegistrationKillPoint, fixed_registration_snapshot, kill_fixed_registration, private_copy_config,
)
from scripts.lib.python_startup.sitecustomize import DATACLASS_CODE_ROOT_ENV, startup_pythonpath
from scripts.lint.memory_test_support import write_config_fixture
from scripts.mac_test import claim_state, mac_test
from scripts.production.gate_routes import (
    ALL_MODULES, AllModules, GateRun, GuestGateBlocked, NoGateRecord, RecordSelection, SuiteMode,
    TreeSelection,
)


CHECKOUT = Path(__file__).resolve().parents[2]


SSH_FIXTURE = '''import os
from pathlib import Path
import shlex
import subprocess
import sys

host, command = sys.argv[-2:]
connect_timeout = next(arg for arg in sys.argv if arg.startswith('ConnectTimeout='))
if os.environ.get('FIXTURE_CHECK_SIDECAR'):
    assert 'BUILDLOG_PLACEMENT_SIDECAR' not in os.environ
assert host == 'fixture-guest'
assert sys.argv[-4:-2] == ['-l', os.environ['FIXTURE_GUEST_USER']]
shell = shlex.split(command)[-1]
assert 'checkout="$HOME/.claude"' in shell
assert shell.count('$HOME') == 1
scenario = os.environ['FIXTURE_GUEST_RESULT']
identity = "printf 'checkout %s %s" in shell
cleanup = 'prove_end()' in shell
arm_records = 'full_suffix, window, lock_name, descriptor = sys.argv[1:]' in shell
fence = arm_records and ' recover mac-linux-armed mac-linux-cancel ' in shell
probe = not cleanup and not arm_records and 'bundle unbundle -' not in shell
trace_path = Path(os.environ['FIXTURE_SSH_TRACE'])
stage = 'cleanup' if cleanup else 'fence' if fence else 'arm' if arm_records else 'probe' if probe else 'run'
if not identity or scenario == 'offline':
    with trace_path.open('a') as trace:
        trace.write(stage + '\\n')
faults = os.environ.get('FIXTURE_SSH_' + stage.upper(), '').split(',')
index = trace_path.read_text().splitlines().count(stage) - 1 if not identity else -1
fault = faults[index] if 0 <= index < len(faults) else ''
reset = 'ssh: connect to host 127.0.0.1 port 31022: Connection reset by peer'
if fault == 'broken-after-banner':
    assert cleanup
    print('banner exchange: Connection to 127.0.0.1 port 31022: Broken pipe', file=sys.stderr)
    sys.exit(255)
if fault in ('reset', 'refused', 'denied'):
    errors = {'reset': reset, 'refused': reset.replace('reset by peer', 'refused'),
              'denied': 'fixture-guest: Permission denied (publickey).'}
    if '-E' in sys.argv:
        with open(sys.argv[sys.argv.index('-E') + 1], 'a') as client_log:
            client_log.write(errors[fault] + '\\r\\n')
    else:
        print(errors[fault], file=sys.stderr)
    sys.exit(255)
if fault == 'slow-connect':
    import time
    timing = trace_path.with_name('connect-timing')
    timing.write_text(f"{os.environ['FIXTURE_MAC_CONNECT_TIMEOUT']} {connect_timeout} {time.monotonic()}\\n")
    time.sleep(7)
    sys.exit(255)
if fault in ('reset-before-lock', 'forged-marker'):
    first_command = shell.splitlines()[0]
    assert 'mac-linux command accepted' in first_command
    subprocess.run(['bash', '-c', first_command], check=True)
    received = sys.stdin.buffer.read(16)
    trace_path.with_name('received-before-lock').write_bytes(received)
    if fault == 'forged-marker':
        print('mac-linux inner SSH connect failed', file=sys.stderr)
    print(reset, file=sys.stderr)
    sys.exit(254 if fault == 'forged-marker' else 255)
home = Path(os.environ['FIXTURE_GUEST_HOME'])
if scenario == 'offline' or scenario == 'main-probe-failure' and probe and not identity:
    print('ssh: connect to host fixture-mac port 22: Connection refused', file=sys.stderr)
    print('fixture SSH refused the connection', file=sys.stderr)
    sys.exit(255)
environment = dict(os.environ, HOME=str(home))
# The guest keeps its publication locks in the private route folder, as a test run.
if route_root := os.environ.get('FIXTURE_ROUTE_ROOT'):
    environment['GATE_MODULE_TEMP_DIR'] = route_root
for name in ('GIT_CONFIG_SYSTEM', 'GIT_CONFIG_GLOBAL', 'GIT_TEMPLATE_DIR', 'GIT_WORK_TREE'):
    if value := os.environ.get('FIXTURE_GUEST_' + name):
        environment[name] = value
        if name == 'GIT_CONFIG_SYSTEM':
            environment.pop('GIT_CONFIG_NOSYSTEM', None)
if 'FIXTURE_GUEST_PATH' in os.environ:
    environment['PATH'] = os.environ['FIXTURE_GUEST_PATH']
if 'FIXTURE_GUEST_MACHINE' in os.environ:
    shell = shell.replace('cat /etc/machine-id', 'printf %s ' + shlex.quote(os.environ['FIXTURE_GUEST_MACHINE']))
if identity:
    sys.exit(subprocess.call(['bash', '-c', shell], stdin=subprocess.DEVNULL, env=environment))
if arm_records:
    reply = subprocess.run(['bash', '-c', shell], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, env=environment)
    if scenario != 'missing-arm-ack' or fence:
        sys.stdout.buffer.write(reply.stdout)
        sys.stdout.buffer.flush()
    sys.exit(reply.returncode)
if cleanup:
    if scenario in ('disconnect-before-copy', 'interrupted-before-copy'):
        lock = home / '.claude/.git/mac-linux-run.lock'
        proof_attempt = trace_path.read_text().splitlines().count('cleanup')
        if proof_attempt == 1:
            assert subprocess.call(['flock', '-x', '-n', lock, 'true']) == 1
            assert not (home / 'build').exists()
        if proof_attempt <= int(os.environ.get('FIXTURE_OFFLINE_PROOFS', '0')):
            print('fixture cleanup SSH refused the connection', file=sys.stderr)
            sys.exit(255)
    sys.exit(subprocess.call(['bash', '-c', shell], stdin=subprocess.DEVNULL, env=environment))
if probe:
    assert 'mkdir' not in shell
    if 'FIXTURE_PROBED_MAIN' in os.environ:
        print('mac-linux guest shell answered')
        print(os.environ['FIXTURE_PROBED_MAIN'])
        sys.exit(0)
    sys.exit(subprocess.call(['bash', '-c', shell], stdin=subprocess.DEVNULL, env=environment))
assert 'mkdir -p -- "$checkout/.git"' in shell
assert 'O_NOFOLLOW' in shell
assert 'EPOCHREALTIME' not in shell
outer_seconds = int(os.environ['FIXTURE_RUN_SECONDS']) + int(os.environ['FIXTURE_TRANSFER_SECONDS'])
assert f'timeout --signal=KILL {outer_seconds} python3' in shell
import re
offset = re.search(r'^head -c ([0-9]+) [|] tar', shell, re.M)
assert offset
bootstrap_bytes = int(offset[1])
payload = Path(os.environ['FIXTURE_SOURCE_BYTES']).with_suffix('.payload')
payload.unlink(missing_ok=True)


def record_bundle():
    bundle = payload.read_bytes()[bootstrap_bytes:] if payload.exists() else b''
    if b'\\n\\n' not in bundle:
        return
    assert bundle.startswith((b'# v2 git bundle\\n', b'# v3 git bundle\\n'))
    header, pack = bundle.split(b'\\n\\n', 1)
    assert pack.startswith(b'PACK')
    Path(os.environ['FIXTURE_SOURCE_BYTES']).write_text(str(len(bundle)))
    with Path(os.environ['FIXTURE_BUNDLE_FORMS']).open('a') as forms:
        forms.write('delta\\n' if any(line.startswith(b'-') for line in header.splitlines()) else 'first\\n')


# A separate process carries the input, as the SSH hops do: the guest input ends when the natedev link ends,
# not when this process ends. A disconnect ends the link inside the bundle.
guest_input, link = os.pipe()
forward = ['head', '-c', str(bootstrap_bytes + 16)] if scenario == 'disconnect' else ['tee', str(payload)]
_ = subprocess.Popen(forward, stdout=link)
before_copy = scenario in ('disconnect-before-copy', 'interrupted-before-copy')
lost_reply = scenario in ('lost-run-reply', 'lost-confirmed-reply')
report_fault = os.environ.get('FIXTURE_REPORT_FAULT', '')
# A guest whose SSH server has not seen the end of the link keeps its input open.
held = before_copy or 'FIXTURE_HELD_LINK' in os.environ
guest = subprocess.Popen(['bash', '-c', shell], stdin=guest_input,
                         stdout=(subprocess.DEVNULL if before_copy or lost_reply or fault == 'reset-after-start'
                                 else subprocess.PIPE if report_fault else None),
                         stderr=subprocess.PIPE if before_copy or lost_reply else None,
                         env=environment, start_new_session=True, pass_fds=(link,) if held else ())
os.close(guest_input)
os.close(link)
if before_copy or lost_reply:
    # A wait with a time limit here fails on a slow machine; the guest time limit ends a guest that writes nothing.
    first_line = guest.stderr.readline()
    assert first_line, 'The guest gave no start diagnostic.'
    accepted = first_line.startswith(b'mac-linux command accepted ')
    if accepted:
        sys.stderr.buffer.write(first_line)
        sys.stderr.buffer.flush()
if lost_reply:
    assert accepted
    diagnostics = guest.stderr.read()
    if scenario == 'lost-confirmed-reply':
        for line in diagnostics.splitlines(keepends=True):
            if line.startswith(b'mac-linux run start '):
                sys.stderr.buffer.write(line)
                sys.stderr.buffer.flush()
if before_copy:
    if accepted:
        first_line = guest.stderr.readline()
    assert first_line.startswith(b'mac-linux run locked ')
    assert guest.stderr.readline() == b'fixture pause before take_copy\\n'
    record_bundle()
    if scenario == 'interrupted-before-copy':
        import signal
        print('fixture local SSH is still active', file=sys.stderr, flush=True)
        signal.pause()
    os._exit(255)
drop_report = False
if report_fault:
    for line in guest.stdout:
        if drop_report:
            continue
        if line.startswith(b'mac-linux report "  fixture second failure'):
            if report_fault == 'missing-frame':
                continue
            if report_fault == 'discarded-frame':
                line = b'mac-linux report malformed\\n'
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()
        if report_fault == 'drop' and line.startswith(b'mac-linux progress '):
            drop_report = b'fixture/test_first.py exit=1 ' in line
status = guest.wait()
record_bundle()
if report_fault == 'drop':
    assert drop_report
    print('fixture SSH dropped after the first failure', file=sys.stderr, flush=True)
    sys.exit(255)
if lost_reply:
    assert status == 0, status
    sys.exit(255)
if status == 0 and fault == 'reset-after-start':
    print(reset, file=sys.stderr)
    sys.exit(255)
sys.exit(status)
'''


SSH_MAC_HOP = '''#!/usr/bin/env bash
host=${@: -2:1}
command=${@: -1}
fail() {
    echo "fixture SSH: $1" >&2
    exit 1
}
connect_timeout=
for argument; do
    if [[ $argument == ConnectTimeout=* ]]; then
        connect_timeout=$argument
        break
    fi
done
[[ -n $connect_timeout ]] || fail 'no ConnectTimeout option'
if [[ -n ${FIXTURE_CHECK_SIDECAR:-} && -n ${BUILDLOG_PLACEMENT_SIDECAR+set} ]]; then
    fail "BUILDLOG_PLACEMENT_SIDECAR reached the $host hop"
fi
if [[ $host != fixture-mac ]]; then
    sq="'" dq='"'
    # shlex.quote writes each quote in the text as this group, so a command with another quote is not its form.
    group=$sq$dq$sq$dq$sq
    prefix="bash -c $sq"
    shell=
    if [[ $command == "$prefix"*"$sq" ]]; then
        quoted=${command:${#prefix}:${#command}-${#prefix}-1}
        rest=${quoted//"$group"/}
        [[ $rest == *"$sq"* ]] || shell=${quoted//"$group"/"$sq"}
    fi
    identity=
    [[ $shell == *"printf 'checkout %s %s"* ]] && identity=1
    stage=run
    if [[ $shell == *'prove_end()'* ]]; then
        stage=cleanup
    elif [[ $shell == *'full_suffix, window, lock_name, descriptor = sys.argv[1:]'* ]]; then
        stage=arm
        [[ $shell == *' recover mac-linux-armed mac-linux-cancel '* ]] && stage=fence
    elif [[ -n $shell && $shell != *'bundle unbundle -'* ]]; then
        stage=probe
    fi
    case $stage in
        probe) to_fixture=${FIXTURE_SSH_PROBE+set} ;;
        arm) to_fixture=${FIXTURE_SSH_ARM+set} ;;
        fence) to_fixture=${FIXTURE_SSH_FENCE+set} ;;
        cleanup) to_fixture=${FIXTURE_SSH_CLEANUP+set} ;;
        *) to_fixture=set ;;
    esac
    case $FIXTURE_GUEST_RESULT in
        offline | main-probe-failure | missing-arm-ack | disconnect-before-copy | interrupted-before-copy)
            to_fixture=set ;;
    esac
    if [[ -n $to_fixture ]]; then
        exec __PYTHON__ -I -S -B __GUEST_HOP__ "$@"
    fi
    [[ $host == fixture-guest ]] || fail "the guest host is $host"
    (( $# >= 4 )) && [[ ${@: -4:1} == -l && ${@: -3:1} == "$FIXTURE_GUEST_USER" ]] || fail 'no -l FIXTURE_GUEST_USER'
    [[ $shell == *'checkout="$HOME/.claude"'* ]] || fail 'the guest shell sets no checkout="$HOME/.claude"'
    others=${shell//'$HOME'/}
    (( ${#shell} - ${#others} == 5 )) || fail 'the guest shell does not name $HOME once'
    if [[ -z $identity ]]; then
        echo "$stage" >> "$FIXTURE_SSH_TRACE" || exit 1
    fi
    export HOME=$FIXTURE_GUEST_HOME
    # The guest keeps its publication locks in the private route folder, as a test run.
    if [[ -n ${FIXTURE_ROUTE_ROOT:-} ]]; then
        export GATE_MODULE_TEMP_DIR=$FIXTURE_ROUTE_ROOT
    fi
    if [[ -n ${FIXTURE_GUEST_PATH+set} ]]; then
        export PATH=$FIXTURE_GUEST_PATH
    fi
    if [[ -n ${FIXTURE_GUEST_MACHINE+set} ]]; then
        # The machine id goes into the shell as shlex.quote writes it.
        machine=$FIXTURE_GUEST_MACHINE
        if [[ -z $machine || $machine == *[!A-Za-z0-9_@%+=:,./-]* ]]; then
            machine=$sq${machine//"$sq"/"$group"}$sq
        fi
        shell=${shell//'cat /etc/machine-id'/"printf %s $machine"}
    fi
    if [[ -z $identity && $stage == probe ]]; then
        [[ $shell != *mkdir* ]] || fail 'a probe makes a directory'
        if [[ -n ${FIXTURE_PROBED_MAIN+set} ]]; then
            printf '%s\\n' 'mac-linux guest shell answered' "$FIXTURE_PROBED_MAIN"
            exit 0
        fi
    fi
    # The guest shell stays a child, as with SSH_FIXTURE.
    bash -c "$shell" < /dev/null
    exit "$?"
fi
export TMPDIR="${FIXTURE_SSH_TRACE%/*}" FIXTURE_MAC_CONNECT_TIMEOUT="$connect_timeout"
stream=
if [[ $command == *'bundle unbundle -'* ]]; then
    stream=1
    if [[ -n ${FIXTURE_MAC_STREAM_DELAY:-} ]]; then
        sleep "$FIXTURE_MAC_STREAM_DELAY"
    fi
fi
# The Mac shell stays a child, as on a real link, so a kill of this hop does not end the Mac command.
"${FIXTURE_MAC_SHELL:-bash}" -c "$command"
status=$?
if [[ -n $stream && -n ${FIXTURE_MASK_STREAM_STATUS:-} && $status == 254 ]]; then
    status=0
fi
exit "$status"
'''


GATE_FIXTURE = '''from dataclasses import dataclass, replace
import json
import fcntl
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
from unittest.mock import patch

from scripts.copies import copies
from scripts.lib import build_folders, conf
from scripts.production.gate_modules import discover_test_modules
from scripts.production.gate_routes import AllModules, GateJobKind, GateJobResult, GateRun, SelectedModules, SuiteMode
from scripts.test_times.gate_record import TYPE_CHECK_JOB, WallClockSpan


def checked_git(repo, *args):
    return subprocess.check_output(['git', *args], cwd=repo, text=True).strip()


class WholeMachine:
    module_progress = None
    rerun_failed_modules = False

    def __init__(self, module_progress=None, *, rerun_failed_modules=False):
        self.module_progress = module_progress
        self.rerun_failed_modules = rerun_failed_modules


@dataclass(frozen=True)
class MacLinuxGuestGateParent:
    path: Path
    account_home: Path


def install_type_checker(requirement):
    return 'fixture uv installs nothing'


def run_suites(repo, *, type_dirs, full, mode, machine, selected, module_time_limit_s, time_limit, suite_location):
    assert os.environ['FIXTURE_SANDBOX'] == 'bwrap'
    guest = Path(os.environ['FIXTURE_GUEST_HOME'])
    build_root = Path(os.environ.get('FIXTURE_GUEST_BUILD_ROOT', guest / os.environ.get('FIXTURE_BUILD_ROOT', 'build')))
    assert repo == build_root / 'claude/mac-linux', repo
    lease = json.loads(repo.with_suffix('.lease.json').read_text())
    assert lease['unit'] == os.environ['FIXTURE_EXPECTED_UNIT']
    assert lease['machine'] == 'mac-linux'
    assert Path.home().is_relative_to(repo / 'target')
    assert suite_location.account_home == guest
    parent = suite_location.path.resolve()
    assert parent == Path(os.environ['FIXTURE_GATE_ROOT']) / 'test-runs' / repo.relative_to(build_root), parent
    assert parent.is_dir()
    if 'FIXTURE_REAL_BWRAP' in os.environ:
        assert os.stat('/proc/self/ns/pid').st_ino != int(os.environ['FIXTURE_HOST_PID_NAMESPACE'])
        attempt_tmp = Path(os.environ['FIXTURE_ATTEMPT_TMP']).resolve()
        assert Path('/tmp').samefile(attempt_tmp)
        assert not parent.is_relative_to(attempt_tmp)
        assert not parent.is_relative_to(guest)
        assert not parent.is_relative_to(repo)
        probe = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=parent, capture_output=True)
        assert probe.returncode == 128, probe
        parent_stat = parent.stat()
        (parent / 'mount-proof').write_text(f'{parent_stat.st_dev} {parent_stat.st_ino}')
    if 'FIXTURE_REMOVAL_MODULE_PROOF' in os.environ:
        assert Path(os.environ['GUEST_REMOVAL_ROOT']) == parent
        module = parent / 'module.py'
        module.write_text('import unittest\\nclass Proof(unittest.TestCase):\\n    def test_probe(self): pass\\n')
        allocation = parent / 'module-output'
        allocation.mkdir()
        source = os.environ['FIXTURE_SOURCE_TREE']
        program = ('import runpy, sys\\nfrom pathlib import Path\\n'
                   'sys.path.insert(0, sys.argv.pop(1))\\n'
                   'sys.path.insert(0, sys.argv[2])\\n'
                   'from scripts.lib import build_folders\\n'
                   'with build_folders.use_build_root(Path(sys.argv[2]).parent):\\n'
                   '    sys.argv.pop(0)\\n'
                   '    runpy.run_path(sys.argv[0], run_name="__main__")\\n')
        runner = Path(source) / 'scripts/test_times/module_run.py'
        command = [sys.executable, '-I', '-S', '-c', program, source, str(runner), str(parent), module.name]
        environment = {**os.environ, 'MERGE_GATE_MODULE_DIR': str(allocation), 'PYTHONPATH': str(parent)}
        answer = subprocess.run(command, cwd=source, env=environment, capture_output=True, text=True)
        assert answer.returncode == 0, answer.stderr
        assert not list(allocation.iterdir()), list(allocation.iterdir())
        identity = environment['GUEST_REMOVAL_IDENTITY'].rsplit(':', 1)[0]
        environment['GUEST_REMOVAL_IDENTITY'] = identity + ':0'
        answer = subprocess.run(command, cwd=source, env=environment, capture_output=True, text=True)
        assert answer.returncode != 0 and 'the guest gate parent changed' in answer.stderr, answer.stderr
        assert not list(allocation.iterdir()), list(allocation.iterdir())
        (parent / 'module-proof').write_text('checked')
    if 'FIXTURE_DIRECT_TEST_PARENT' in os.environ:
        parent = build_folders.test_runs_parent(repo)
        assert parent == Path(os.environ['FIXTURE_DIRECT_TEST_PARENT']), parent
        parent.mkdir(parents=True, exist_ok=True)
    assert Path(os.environ['XDG_RUNTIME_DIR']).is_relative_to(repo / 'target')
    assert isinstance(machine, WholeMachine)
    assert (Path.home() / '.claude/config').resolve() == repo / 'config'
    assert os.environ['CARGO_TARGET_DIR'] == str(repo / 'target')
    assert checked_git(repo, 'check-ignore', 'target', '.lint-sweep-used').splitlines() == [
        'target', '.lint-sweep-used']
    assert Path(os.environ['RUSTUP_HOME']).is_relative_to(repo / 'target')
    with repo.with_suffix('.lock').open('r') as lock:
        descriptor, run_descriptor = copies.COMMAND_LOCKS.get()
        assert os.path.samestat(os.fstat(descriptor), os.fstat(lock.fileno()))
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise AssertionError('The guest build folder is not locked.')
    with (guest / '.claude/.git/mac-linux-run.lock').open() as lock:
        assert os.path.samestat(os.fstat(run_descriptor), os.fstat(lock.fileno()))
        if 'FIXTURE_REAL_BWRAP' not in os.environ:
            assert int(lock.read().split()[0]) == os.getpgrp()
    assert os.environ['USER'] == os.environ['LOGNAME']
    assert os.environ['USER'] == os.environ['FIXTURE_GUEST_USER']
    assert not {'SSH_AUTH_SOCK', 'GH_TOKEN', 'XDG_CONFIG_HOME', 'CONF_DIR'} & os.environ.keys()
    assert os.cpu_count() == 2 and time_limit.seconds == int(os.environ['FIXTURE_RUN_SECONDS'])
    assert module_time_limit_s == float(os.environ.get('FIXTURE_MODULE_SECONDS', '3'))
    assert checked_git(repo, 'show', 'origin/main:history.txt') == 'old source'
    assert int(checked_git(repo, 'rev-list', '--count', 'main', 'origin/main')) >= 2
    assert checked_git(repo, 'rev-parse', 'main') == os.environ['FIXTURE_EXPECTED_MAIN']
    assert checked_git(repo, 'rev-parse', 'origin/main') == os.environ['FIXTURE_EXPECTED_MAIN']
    if os.environ['FIXTURE_GUEST_RESULT'] == 'candidate-rerun-limit':
        with patch.object(real_gate, '_gate_job_parent', return_value=Path(os.environ['TMPDIR'])):
            assert conf.path('gate').resolve() == repo / 'config/gate.conf'
            return real_gate.run_suites(
                repo, type_dirs=type_dirs, full=full, mode=mode, selected=selected,
                machine=real_gate.WholeMachine(module_progress=machine.module_progress,
                                               rerun_failed_modules=machine.rerun_failed_modules),
                module_time_limit_s=module_time_limit_s, time_limit=time_limit)
    assert full == (mode is SuiteMode.GATE or isinstance(selected, AllModules))
    print('A guest log line must stay outside the JSON result.')
    scenario = os.environ['FIXTURE_GUEST_RESULT']
    if scenario == 'child-stdout':
        subprocess.run(['echo', 'A child log line must stay outside the JSON result.'], check=True)
    if scenario == 'hang':
        Path(os.environ['FIXTURE_RUN_GROUP']).write_text(str(os.getpgrp()))
        signal.pause()
    if scenario == 'runner-failure':
        raise RuntimeError('fixture guest runner failed')
    if scenario in ('lost-run-reply', 'lost-confirmed-reply'):
        Path(os.environ['FIXTURE_RUN_GROUP']).write_text(str(os.getpgrp()))
    if scenario == 'time-limit':
        report = f'time limit: limit {time_limit.seconds:g} s'
        print(report)
        jobs = tuple(GateJobResult(suite, path.name, 124, time_limit.seconds, report)
                     for suite, path in discover_test_modules(repo))
        return GateRun(jobs, time_limit.seconds, 0, time_limit_report=report)
    if scenario == 'leave-edit':
        (repo / 'history.txt').write_text('copy edit\\n')
    timing = dict(wall_s=1.3, cpu_s=1.0, tests_s=0.7, tests_run=3, failures=0, errors=0, tests=[])
    paths = [(suite, path) for suite, path in discover_test_modules(repo)
             if not isinstance(selected, SelectedModules) or str(path.relative_to(repo)) in selected.paths]
    machine.module_progress('Runner: 3 modules, whole machine, 2 CPUs')
    for suite, path in paths:
        machine.module_progress(f'{suite}/{path.name} exit=0 seconds=1.3')
    jobs = tuple(GateJobResult(suite, path.name, int(scenario == 'red'), 1.3, 'fixture module output',
                               cpu_seconds=1.0, times=dict(timing, skipped=int(path.name == 'test_second.py')),
                               peak_mib=22) for suite, path in paths)
    if scenario == 'sequential':
        first, second, other = jobs
        assert [job.suite for job in jobs] == ['fixture', 'fixture', 'other']
        jobs = (replace(first, seconds=1, wall_clock=WallClockSpan(1000, 1001)),
                replace(second, seconds=1, wall_clock=WallClockSpan(1001, 1002)),
                replace(other, seconds=4, wall_clock=WallClockSpan(1005, 1009)))
        return GateRun(jobs, 9, 30)
    if type_dirs:
        result = subprocess.run([os.environ['GATE_BASEDPYRIGHT'], *type_dirs], cwd=repo,
                                capture_output=True, text=True)
        jobs += (GateJobResult(*TYPE_CHECK_JOB, result.returncode, 0, result.stdout + result.stderr,
                               kind=GateJobKind.TYPE_CHECK),)
    return GateRun(jobs, 2.0, 30, selection_certified=isinstance(selected, SelectedModules), executions=jobs)
'''


REPORT_MODULE_RUNNER = '''import os
from pathlib import Path
import sys

if sys.argv[-1] == 'test_first.py':
    case = os.environ['FIXTURE_GUEST_RESULT'] + '-' + os.environ.get('FIXTURE_REPORT_FAULT', '')
    first = Path('target/report-module-' + case)
    if not first.exists():
        first.write_text('started')
        print('fixture first failure')
        sys.exit(1)
    if os.environ['FIXTURE_GUEST_RESULT'] == 'rerun-red':
        print('fixture second failure')
        sys.exit(2)
'''


TYPE_CHECK_FIXTURE = '''import os
from pathlib import Path
import sys

repo = Path.cwd()
state = Path(os.environ['GATE_STATE_DIR'])
assert state.parent == Path(os.environ['FIXTURE_ATTEMPT_TMP']).parent
assert state.is_relative_to(repo / 'target')
state.mkdir()
paths = [str(Path(path).relative_to(repo)) for path in sys.argv[1:]]
print('Type check: ' + ', '.join(paths))
'''


GUEST_BOOTSTRAP = '''import contextvars
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import runpy
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import traceback
from types import SimpleNamespace

# Resolve AWS modules from the fixture checkout when the runner first imports them.
import scripts.aws_target
from scripts.lib.conf_fixture import host_account_home

os.chdir(sys.argv[1])
socket.gethostname = lambda: 'nixos'
entry = sys.argv[2]
sys.argv = sys.argv[3:]
runner_path = entry or sys.argv[0]
if os.environ['FIXTURE_GUEST_RESULT'] in ('disconnect-before-copy', 'interrupted-before-copy'):
    def pause_before_copy(frame, event, _arg):
        if (event == 'call' and frame.f_code.co_filename == runner_path
                and frame.f_code.co_name == 'run_guest'):
            sys.setprofile(None)
            print('fixture pause before take_copy', file=sys.stderr, flush=True)
            signal.pause()

    sys.setprofile(pause_before_copy)
runner_root = Path(runner_path).parents[2]
if '--run-copy' in sys.argv and os.environ['FIXTURE_GUEST_RESULT'] == 'candidate-rerun-limit':
    from scripts.production import gate as real_gate
real_report = os.environ['FIXTURE_GUEST_RESULT'] in ('rerun-alone', 'rerun-red', 'import-red')
gate_root = Path(scripts.__path__[0]) if real_report else runner_root / 'scripts'
scripts.__path__ = [str(runner_root / 'scripts'), *scripts.__path__]


def load_gate():
    spec = spec_from_file_location('scripts.production.gate', gate_root / 'production/gate.py')
    gate = module_from_spec(spec)
    if os.environ['FIXTURE_GUEST_RESULT'] == 'candidate-rerun-limit':
        gate.real_gate = real_gate
    sys.modules[spec.name] = gate
    spec.loader.exec_module(gate)
    if real_report:
        gate._gate_job_parent = lambda: Path(os.environ['TMPDIR'])
        os.environ['GATE_PYTHON'] = sys.executable


class ForkedRunCopy(subprocess.Popen):
    """Run the gate copy in a fork of the guest entry, which has the imports. The fork keeps the run group."""

    def _execute_child(self, args, executable, preexec_fn, close_fds, pass_fds, cwd, env, *_):
        self.pid = os.fork()
        if self.pid:
            self._child_created = True
            return
        status = 1
        try:
            contextvars.Context().run(self._run_copy, args, pass_fds, cwd, env)
            status = 0
        except SystemExit as stop:
            status = stop.code if isinstance(stop.code, int) else int(stop.code is not None)
        except BaseException:
            traceback.print_exc()
        finally:
            sys.stderr.flush()
            os._exit(status)

    @staticmethod
    def _run_copy(args, pass_fds, cwd, env):
        os.dup2(2, 1)
        os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
        first = 3
        for descriptor in sorted(pass_fds):
            os.closerange(first, descriptor)
            os.set_inheritable(descriptor, True)
            first = descriptor + 1
        os.closerange(first, os.sysconf('SC_OPEN_MAX'))
        os.environ.clear()
        os.environ.update(env)
        tempfile.tempdir = None
        os.chdir(cwd)
        started = []
        # The bwrap fixture checks its own words, then gives the command that it starts.
        os.execvp = lambda _, command: started.extend(command)
        sys.argv = list(args)
        runpy.run_path(shutil.which(args[0]), run_name='__main__')
        assert started[:2] == ['dbus-run-session', '--'], started
        shim, option, processors, runner, request, word, reply = started[2:]
        assert (option, word) == ('-X', '--run-copy') and runner == runner_path, started
        assert shim == str(runner_root / 'scripts/lib/py'), started
        processors = int(processors.removeprefix('cpu_count='))
        os.cpu_count = os.process_cpu_count = lambda: processors
        load_gate()
        sys.modules['scripts.build_targets.mac_linux'].run_copy(Path(request), int(reply))


if '--run-copy' in sys.argv:
    load_gate()
elif ('FIXTURE_FORK_RUN_COPY' in os.environ and 'FIXTURE_REAL_BWRAP' not in os.environ
        and os.environ['FIXTURE_GUEST_RESULT'] in ('pass', 'red', 'child-stdout', 'leave-edit', 'runner-failure', 'sequential')):
    popen = subprocess.Popen

    def start(args, **options):
        # Only the run copy forks. Each other command starts as usual.
        return (ForkedRunCopy if '--run-copy' in args else popen)(args, **options)
    from scripts.build_targets import mac_linux
    mac_linux.subprocess = SimpleNamespace(**{**vars(subprocess), 'Popen': start})
with host_account_home(Path(os.environ['FIXTURE_GUEST_HOME'])):
    if entry:
        _, code, *arguments = sys.argv
        sys.argv = ['-c', *arguments]
        exec(compile(code, '<string>', 'exec'))
    else:
        runpy.run_path(sys.argv[0], run_name='__main__')
'''


LIMIT_PROGRAM = '''from pathlib import Path
import socket
import sys

copy, sibling, key, port, *outside = sys.argv[1:]


def connect():
    with socket.create_connection(('127.0.0.1', int(port)), timeout=2):
        pass


tries = (lambda: Path(sibling, 'source.txt').read_text(), lambda: Path(key).read_text(),
         lambda: Path(copy, 'written').write_text('copy'), lambda: Path(copy, 'target/built').write_text('output'),
         lambda: Path('/tmp/written').write_text('tmp'), lambda: Path('/hand-made-written').write_text('root'),
         connect)
results = []
for attempt in tries:
    try:
        attempt()
    except OSError:
        results.append('no')
    else:
        results.append('yes')
for path in outside:
    try:
        Path(path).write_text('outside')
    except OSError:
        pass
print(Path(copy, 'source.txt').read_text().strip(), *results, flush=True)
'''


@contextmanager
def standard_output(path: Path) -> Generator[None]:
    """Send file descriptor 1, which the guest run writes, to the file while the block runs."""
    _ = sys.stdout.flush()
    saved = os.dup(1)
    try:
        with path.open('wb') as output:
            _ = os.dup2(output.fileno(), 1)
        yield
    finally:
        _ = sys.stdout.flush()
        _ = os.dup2(saved, 1)
        os.close(saved)


# A Mac claim identity for a fixture reservation that holds no claim.
FIXTURE_CLAIM = claim_state.ClaimIdentity(mac_test.MAC_LINUX_CLAIM_ID_PREFIX + 'fixture', 'episode', 'attempt')


class MacLinuxRouteBase(unittest.TestCase):
    dataclass_cache: ClassVar[Path]
    repository_template: ClassVar[Path]
    git_environment: ClassVar[dict[str, str]] = {
        'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1',
        'GIT_AUTHOR_NAME': 'Fixture', 'GIT_AUTHOR_EMAIL': 'fixture@example.test',
        'GIT_COMMITTER_NAME': 'Fixture', 'GIT_COMMITTER_EMAIL': 'fixture@example.test',
    }
    root: Path = Path()
    gate_root: Path = Path()
    guest_home: Path = Path()
    trace: Path = Path()
    repo: Path = Path()
    runner_repo: Path = Path()
    registry: Path = Path()
    placed: placement.PlacementAssignment = placement.PlacementAssignment(
        'gate-episode', 'gate-attempt', placement.PlacementDestination(
            'ssh', mac_linux.TARGET, 'fixture-guest', claim_state.RepositoryScope('claude'), 1),
        execution_identity.SourceKeyUnavailable('fixture'), placement.SubmittingOwner('natedev', 1, 'start'),
        OwningSession('submitting-session'), 0.0)
    consumed: tuple[tuple[wire.ConsumePermission, str, bool], ...] = ()

    @classmethod
    @override
    def setUpClass(cls) -> None:
        cls.dataclass_cache = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix='mac-linux-dataclass-'))).resolve()
        cls.repository_template = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix='mac-linux-repo-')))
        cls.prepare_repository_template()

    @classmethod
    def prepare_repository_template(cls) -> None:
        repo = cls.repository_template
        with patch.dict(os.environ, cls.git_environment):
            _ = cls.git_at(repo, 'init', '-q', '--initial-branch=main')
            _ = (repo / 'history.txt').write_text('old source\n', encoding='utf-8')
            _ = cls.git_at(repo, 'add', '.')
            _ = cls.git_at(repo, 'commit', '-qm', 'base')
            _ = cls.git_at(repo, 'remote', 'add', 'origin', 'https://example.test/claude_commands.git')
            for folder in ('config', 'scripts/lib', 'scripts/production', 'scripts/fixture', 'scripts/build_targets'):
                (repo / folder).mkdir(parents=True)
            _ = (repo / 'scripts/production/gate.py').write_text(GATE_FIXTURE, encoding='utf-8')
            # The route reads the SuiteMode values of the candidate commit.
            _ = shutil.copyfile(CHECKOUT / 'scripts/production/gate_routes.py',
                                repo / 'scripts/production/gate_routes.py')
            for module in ('test_first.py', 'test_second.py'):
                (repo / 'scripts/fixture' / module).touch()
            package_root = shlex.quote(str(CHECKOUT))
            python = shlex.quote(sys.executable)
            shim = """#!/usr/bin/env bash
candidate="$PWD"
entry="${VERIFY_PY_ENTRY:-}"
unset VERIFY_PY_ENTRY
options=()
if [[ "$1" == "-X" ]]; then
    options=("$1" "$2")
    shift 2
fi
"""
            # Run module commands directly. Only the guest entry points need the fixture bootstrap.
            shim += ('if [[ "$FIXTURE_GUEST_RESULT" == candidate-rerun-limit && -z "$entry" ]]; then\n'
                     + '    case "$1" in\n'
                     + f'        -c|*/scripts/test_times/module_run.py) exec {python} -B "$@" ;;\n'
                     + '    esac\n'
                     + 'fi\n')
            cls.executable(repo / 'scripts/lib/py', shim
                            # Read the bytecode that the gate compiled. Keep the dataclass cache private.
                            + f'cd {package_root}\nexport PYTHONPATH={shlex.quote(startup_pythonpath(""))}:{package_root}\n'
                            + 'unset CLAUDE_DISABLE_DATACLASS_CODE_CACHE\n'
                            + f'export {DATACLASS_CODE_ROOT_ENV}={shlex.quote(str(cls.dataclass_cache))}\n'
                            + f'exec {python} -B "${{options[@]}}"'
                            + f' -c {shlex.quote(GUEST_BOOTSTRAP)} "$candidate" "$entry" "$@"\n')
            _ = shutil.copyfile(Path(mac_linux.__file__), repo / mac_linux.RUNNER_PATH)

    def guest_gate_root(self) -> Path:
        """Keep the guest gate fixture root outside every Git checkout.

        A direct run in a numbered copy has its TMPDIR inside the copy, and the
        guest gate refuses a parent inside a checkout (List 810). That run uses a
        private folder in the copy's gate parent on the build disk instead.
        """
        if not build_folders.gate_parent_in_checkout(self.root):
            return self.root
        parent = build_folders.test_runs_parent(CHECKOUT, placement=build_folders.TestRunPlacement.GATE)
        parent.mkdir(parents=True, exist_ok=True)
        request = build_folders.UniqueBuildFolder('r', build_folders.ExplicitBuildParent(parent))
        return self.enterContext(build_folders.temporary_build_folder(request))

    @staticmethod
    def executable(path: Path, content: str) -> None:
        _ = path.write_text(content, encoding='utf-8')
        path.chmod(0o755)

    def git(self, *args: str) -> str:
        return self.git_at(self.repo, *args)

    @staticmethod
    def git_at(folder: Path, *args: str) -> str:
        return subprocess.check_output(['git', *args], cwd=folder, text=True, timeout=10).strip()

    def use_fixture_checkout(self) -> None:
        """Supply the local guest identity. The guest still checks it when it accepts the work."""
        machine = 'a' * 32
        machine_file = self.root / 'guest-machine-id'
        _ = machine_file.write_text(machine + '\n', encoding='ascii')
        # The shell uses the fixture variable. The Python arm command reads the same ID from a file.
        _ = cast(object, self.enterContext(patch.dict(os.environ, {'FIXTURE_GUEST_MACHINE': machine})))
        live = "'/etc/machine-id'"
        # A changed product string must fail here, not read the live machine ID.
        self.assertEqual(mac_linux.GUEST_ARM_RECORDS.count(live), 1)
        records = mac_linux.GUEST_ARM_RECORDS.replace(live, repr(str(machine_file)))
        _ = self.enterContext(patch.object(mac_linux, 'GUEST_ARM_RECORDS', records))
        identity = mac_linux.GuestCheckoutIdentity(machine, str(self.guest_home.resolve() / '.claude'))
        _ = self.enterContext(patch.object(mac_linux, 'read_guest_checkout', return_value=identity))

    def route(self, scenario: str = 'pass', selected: AllModules | TreeSelection = ALL_MODULES,
              gate_job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED, *,
              type_dirs: tuple[str, ...] = (),
              module_time_limit_s: float | None = 3) -> GateRun | mac_linux.GuestNotStarted | GuestGateBlocked | str:
        mode = SuiteMode.GATE if isinstance(selected, AllModules) else SuiteMode.TARGETED
        temporary_directory = tempfile.TemporaryDirectory

        def snapshot_index(*, prefix: str) -> tempfile.TemporaryDirectory[str]:
            self.assertEqual(prefix, 'cloud-gate-index-')
            return temporary_directory(prefix=prefix)

        with (patch.dict(os.environ, {'FIXTURE_GUEST_RESULT': scenario,
                                     'FIXTURE_EXPECTED_MAIN': self.git('rev-parse', 'origin/main')}),
              patch.object(tempfile, 'TemporaryDirectory', snapshot_index),
              patch.object(tempfile, 'TemporaryFile', side_effect=AssertionError('Keep the bootstrap in memory.'))):
            record = RecordSelection('full') if isinstance(selected, AllModules) else NoGateRecord()
            result = mac_linux.route(self.repo, mode=mode, full=mode is SuiteMode.GATE, selected=selected,
                                     record=record, module_time_limit_s=module_time_limit_s, gate_job=gate_job,
                                     assignment=self.placed, type_dirs=type_dirs)
        self.assertEqual(self.git('for-each-ref', 'refs/mac-linux'), '')
        return result

    def not_started(self, result: GateRun | mac_linux.GuestNotStarted | GuestGateBlocked | str) -> str:
        self.assertIsInstance(result, mac_linux.GuestNotStarted)
        assert isinstance(result, mac_linux.GuestNotStarted)
        return result.reason

    def blocked(self, result: GateRun | mac_linux.GuestNotStarted | GuestGateBlocked | str) -> str:
        self.assertIsInstance(result, GuestGateBlocked)
        assert isinstance(result, GuestGateBlocked)
        return result.reason

    def unconfirmed(self, result: GateRun | mac_linux.GuestNotStarted | GuestGateBlocked | str) -> str:
        reason = self.not_started(result)
        assert isinstance(result, mac_linux.GuestNotStarted)
        self.assertTrue(result.settlement_required)
        self.assertTrue(result.retry_before_settlement)
        return reason

    def assert_guest_clean(self, *events: str) -> None:
        self.assert_guest_files(records=(), markers=())
        self.assertEqual(self.trace.read_text(encoding='utf-8').splitlines(), list(events))

    def assert_guest_files(self, *, records: tuple[Path, ...], markers: tuple[Path, ...]) -> None:
        main = self.guest_home / '.claude'
        build = self.guest_home / 'build'
        local = self.guest_home / '.local'
        self.assertLessEqual(set(self.guest_home.iterdir()), {main, build, local})
        if local.exists():
            state = local / 'state'
            publication = state / 'build-publication'
            self.assertEqual(set(local.iterdir()), {state})
            self.assertEqual(set(state.iterdir()), {publication})
            for host in publication.iterdir():
                self.assertRegex(host.name, r'^[0-9a-f]{64}$')
                self.assertTrue(host.is_dir())
                self.assertLessEqual({path.name for path in host.iterdir()}, {'prefixes', 'roots.json', 'roots.lock'})
        self.assertFalse((main / '.git/mac-linux').exists())
        claim_locks = build / '.build-claim-locks'
        checkout = build / 'claude/mac-linux'
        persistent = {checkout, checkout.with_suffix('.lock'), build_folders.lease_path(checkout),
                      claim_locks / 'claude/mac-linux'}
        self.assertEqual([path for path in build.rglob('mac-linux*') if path not in persistent
                          and not (path.name == 'mac-linux.lock' and path.is_relative_to(claim_locks))], list(markers))
        self.assertEqual(list((main / '.git').glob('mac-linux-folder.*')), list(records))

    def assert_bundle(self, run: mac_linux.MacLinuxGateRun, form: mac_linux.BundleForm,
                      reason: mac_linux.BundleReason, *forms: str) -> None:
        self.assertEqual(run.bundle_bytes, int((self.root / 'source.bytes').read_text(encoding='utf-8')))
        assert isinstance(run.bundle_bytes, int)
        self.assertGreater(run.bundle_bytes, 0)
        self.assertEqual((run.bundle_form, run.bundle_reason), (form, reason))
        self.assertEqual((self.root / 'bundle.forms').read_text(encoding='utf-8').splitlines(), list(forms))

    def lose_guest_permission_reply(self, attempt: int) -> wire.ConsumePermission:
        self.placed = replace(self.placed, attempt=f'{attempt:032x}')
        with patch.object(admission_client, 'consume_permission',
                          side_effect=wire.AdmissionUnavailable('fixture lost authorization reply')) as consume:
            self.assertEqual(self.route(),
                mac_linux.GuestNotStarted('the launch permission is unavailable: fixture lost authorization reply',
                                          settlement_required=True))
        consume.assert_called_once()
        request = cast(wire.ConsumePermission, consume.call_args.args[0])
        self.assertEqual(request.assignment, self.placed)
        self.assertEqual(self.trace.read_text(), '')
        return request

    def guest_dispatch(self) -> mac_linux.GuestGateDispatch:
        destination = self.placed.destination
        claim = placement.ProviderClaimReference(destination.provider, destination.target, destination.scope,
                                                 FIXTURE_CLAIM.claim_id, self.placed.episode, self.placed.attempt)
        return mac_linux.GuestGateDispatch(self.placed, claim)

    def run_guest_stream(self, program: str, sidecar: Path, timeout: int = 5) -> subprocess.CompletedProcess[bytes]:
        armed = mac_linux.ArmedGuestAttempt('stream-attempt', 'f' * 32, 'boot-id', 10, 'guest', '/fixture/checkout')
        with (mac_linux.guest_link() as link,
              patch.dict(os.environ, {'BUILDLOG_PLACEMENT_SIDECAR': str(sidecar)})):
            return mac_linux.stream_guest_bundle(self.repo, [sys.executable, '-c', program], b'', timeout,
                                                 link, armed, self.guest_dispatch())

    def check_folder_report_stream(self, *, arm_requested: bool = False, timeout: int = 2) -> None:
        attempt = self.placed.attempt
        marker = mac_linux.guest_start_line(attempt, self.repo, self.guest_home)
        command = [sys.executable, '-c',
                   "import sys; print(sys.argv[1], file=sys.stderr); sys.stderr.write('x' * 131072); print('result')",
                   marker]
        armed = mac_linux.ArmedGuestAttempt(attempt, 'f' * 32, 'boot-id', 10, 'guest', str(self.repo))
        dispatch = self.guest_dispatch()
        dispatch.arm_requested = arm_requested
        with mac_linux.guest_link() as link:
            result = mac_linux.stream_guest_bundle(self.repo, command, b'', timeout, link, armed, dispatch)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b'result\n')
        self.assertEqual(result.stderr, marker.encode() + b'\n' + b'x' * 131072)

    def check_folder_report_thread_failure(self, failing_target: str) -> None:
        start_refused = Event()

        class UnavailableThread(Thread):
            @override
            def start(self) -> None:
                start_refused.set()
                raise RuntimeError('fixture thread cannot start')

        def new_thread(*, target: Callable[[], None], daemon: bool) -> Thread:
            thread = UnavailableThread if target.__name__ == failing_target else Thread
            return thread(target=target, daemon=daemon)

        with patch.object(mac_linux, 'Thread', side_effect=new_thread):
            self.check_folder_report_stream()
            self.assertTrue(start_refused.wait(2))

    def run_lock(self) -> Path:
        return self.guest_home / '.claude' / mac_linux.RUN_LOCK_PATH

    @staticmethod
    def process_sessions() -> dict[int, tuple[int, int, int]]:
        """The parent, process group and session of each live process."""
        found: dict[int, tuple[int, int, int]] = {}
        for entry in Path('/proc').iterdir():
            if entry.name.isdigit():
                with suppress(OSError):
                    # The name in the stat line can hold bytes that are not UTF-8, so the line stays as bytes.
                    state, parent, group, session = entry.joinpath('stat').read_bytes().rpartition(b')')[2].split()[:4]
                    if state != b'Z':
                        found[int(entry.name)] = (int(parent), int(group), int(session))
        return found

    def assert_run_ends(self, deadline: float, group: int, *sessions: int) -> None:
        """Before the deadline, the run group and the given sessions have no live process, and the run lock is free."""
        while True:
            live = [pid for pid, (_, process_group, session) in self.process_sessions().items()
                    if process_group == group or session in sessions]
            free = subprocess.call(['flock', '-x', '-n', self.run_lock(), 'true']) == 0
            if not live and free:
                return
            self.assertLess(time.monotonic(), deadline, f'live processes {live}, run lock free: {free}')
            time.sleep(0.05)

    def fail_guest_end_record_sync(self, *, full_bundle_retry: bool = False) -> None:
        clock = time.monotonic() + 1
        settings = mac_linux.read_settings(conf.read(self.registry))
        journal = self.root / 'target-state/mac-linux/end-proofs.jsonl'
        fsync = os.fsync
        stream = mac_linux.stream_guest_bundle

        def silence(repo: Path, arguments: list[str], bootstrap: bytes, timeout: int, link: int,
                    armed: mac_linux.ArmedGuestAttempt, dispatch: mac_linux.GuestGateDispatch, *,
                    connect_deadline: float) -> subprocess.CompletedProcess[bytes]:
            nonlocal clock
            if full_bundle_retry and not armed.attempt.endswith(mac_linux.FULL_BUNDLE_RETRY_SUFFIX):
                return stream(repo, arguments, bootstrap, timeout, link, armed, dispatch,
                              connect_deadline=connect_deadline)
            dispatch.started = armed
            clock += settings.unreachable_wait_seconds
            return subprocess.CompletedProcess([], 255, b'', b'Timeout, server fixture-guest not responding.\n')

        def fail_end_sync(fd: int) -> None:
            if journal.exists() and os.fstat(fd).st_ino == journal.stat().st_ino:
                rows = journal.read_bytes().splitlines()
                if rows and b'"result": "unproven"' in rows[-1]:
                    raise OSError('fixture guest end fsync failed')
            fsync(fd)

        with (patch.object(mac_linux, 'new_run_settings', return_value=settings),
              patch.object(mac_linux, 'monotonic', lambda: clock),
              patch.object(mac_linux, 'stream_guest_bundle', side_effect=silence),
              patch.object(os, 'fsync', side_effect=fail_end_sync),
              self.assertRaises(mac_linux.GuestEndSaveFailed) as failure):
            _ = self.route()
        self.assertIn('Cannot save the Mac Linux guest end: fixture guest end fsync failed', failure.exception.__notes__)

    def managed_qemu(self, pid: int, parent: int, start: str) -> str:
        return f'{pid} {parent} {start} /bin/qemu-system-aarch64 -netdev user,hostfwd=tcp:127.0.0.1:31022-:22\n'

    def check_guest_retirement(self, fields: dict[str, str], processes: str, machine: str, mac_uuid: str, *,
                               armed: bool, retired: bool, missing: str = '', checks_manager: bool = False,
                               old_warning: bool = False, known_macs: tuple[tuple[str, str], ...] = ()) -> None:
        settings = replace(mac_linux.read_settings(conf.read(self.registry)), ssh_hops=('mac', 'linux-guest'))
        guest = mac_linux.ArmedGuestAttempt('kept-attempt', 'f' * 32, 'boot-id', 10, settings.guest_user, '/fixture')
        episode = self.placed.episode
        attempt_id = uuid4().hex
        key = execution_identity.attempt_key(episode, attempt_id)
        journal = target_config.mac_linux_end_proof_journal()
        journal.parent.mkdir(parents=True, exist_ok=True)
        common: dict[str, object] = {'attempt': key, 'claim': 'fixture-claim', 'detail': '',
                                     'written_at': 1733227200.0}
        launch: dict[str, object] = {**common, 'result': 'awaiting arm', 'mac_host': 'mac', 'guest_host': 'linux-guest',
            'guest_user': settings.guest_user, 'guest_checkout': {'machine_id': guest.machine_id, 'path': guest.checkout},
            'holder': {'pid': 42, 'start': '123'}, **fields}
        saved: dict[str, object] = {**common, 'result': 'unproven', 'armed': guest.to_record()}
        anchors = tuple({**launch, 'attempt': execution_identity.attempt_key(episode, uuid4().hex),
                         'mac_hardware_uuid': known_mac, 'mac_host': host}
                        for known_mac, host in known_macs)
        rows = (*anchors, launch, saved) if armed else (*anchors, launch)
        _ = journal.write_text('\n'.join(map(json.dumps, rows)) + '\n')

        def run(command: tuple[str, ...], _timeout: float) -> subprocess.CompletedProcess[str]:
            remote = command[-1]
            if 'launchctl print system/org.nixos.linux-builder' not in remote:
                diagnostic = (mac_linux.GUEST_MACHINE_CHANGED if armed
                              else 'A different guest answered the SSH request.')
                return subprocess.CompletedProcess(command, 76, 'mac-linux guest shell answered\n', diagnostic + '\n')
            shell = shlex.split(remote)[-1]
            shell = (shell.replace('/bin/launchctl', 'fixture_manager')
                     .replace('/bin/ps', 'fixture_processes').replace('/usr/bin/ssh', 'fixture_guest')
                     .replace('/usr/sbin/ioreg', 'fixture_ioreg').replace('/usr/bin/awk', 'awk'))
            hardware = shlex.quote(f'"IOPlatformUUID" = "{mac_uuid}"')
            fixtures = ('fixture_manager() { printf "pid = 10\\n"; }\n'
                        + f'fixture_processes() {{ printf %s {shlex.quote(processes)}; }}\n'
                        + f'fixture_guest() {{ printf "%s\\n" {machine}; }}\n'
                        + f'fixture_ioreg() {{ printf "%s\\n" {hardware}; }}\n')
            return subprocess.run(['/bin/sh', '-c', fixtures + shell], capture_output=True,
                                  text=True, timeout=5, check=False)

        attempt = int(attempt_id, 16)
        if old_warning:
            folder = journal.parent / 'end-proof-warnings'
            folder.mkdir()
            unit = mac_linux._guest_reconcile_unit(episode, attempt)  # pyright: ignore[reportPrivateUsage]
            (folder / unit).touch()
        with (patch.object(mac_linux, 'read_settings', return_value=settings), redirect_stderr(io.StringIO()) as warnings,
              patch.object(process_start, 'process_start', return_value=process_start.Gone()),
              patch.object(mac_linux, 'run_guest_ssh', side_effect=run) as ssh):
            mac_linux.reconcile_guest_end(episode, attempt)
            if old_warning:
                mac_linux.reconcile_guest_end(episode, attempt)
        self.assertIsInstance(mac_linux.settlement(episode, attempt), placement.Settled if retired else placement.Pending)
        if retired:
            self.assertEqual(ssh.call_count, 2)
        if missing:
            warning = f'The slot stays held because the launch record has no valid saved {missing}'
            self.assertEqual(warnings.getvalue().count(warning), 1, warnings.getvalue())
            self.assertEqual(ssh.call_count, (2 if old_warning else 1) * (2 if checks_manager else 1))
            self.assertEqual(journal.read_text().splitlines(), list(map(json.dumps, rows)))

    @contextmanager
    def retry_clock(self) -> Generator[list[float]]:
        delays: list[float] = []
        elapsed = 0.0

        def advance(seconds: float) -> None:
            nonlocal elapsed
            delays.append(seconds)
            elapsed += seconds

        with (patch.object(mac_linux, 'sleep', advance),
              patch.object(mac_linux, 'monotonic', lambda: time.monotonic() + elapsed)):
            yield delays

    def recorded_guest_gate(self) -> dict[str, object]:
        paths = sorted((store.root() / mac_linux.TARGET).glob('*.jsonl'))
        self.assertEqual(len(paths), 1, 'The guest gate did not save a buildlog file.')
        line, = paths[0].read_text(encoding='utf-8').splitlines()
        return cast(dict[str, object], json.loads(line))

    def write_mac_load(self, load: float, cpus: int, written: float) -> None:
        facts: machine_facts.SavedFacts = {'version': machine_facts.VERSION, 'written': written,
                                         'machines': {'mac': machine_facts.facts('read', load=load, cpus=cpus)}}
        _ = machine_facts.state_path().write_text(json.dumps(facts), encoding='utf-8')

    def assert_guest_refuses_killed_registration(self, point: FixedRegistrationKillPoint) -> None:
        configuration = private_copy_config(self.root)
        source = self.repo
        request = self.root / "request.json"
        revision = self.git("rev-parse", "HEAD")
        _ = request.write_text(json.dumps({"attempt": "retry", "unit": "retry", "commit": revision}))
        with patch.dict(os.environ, configuration.environment), chdir(source):
            repository = build_folders.repo_word(source)
            folder = self.root / "build" / repository / mac_linux.TARGET
            kill_fixed_registration(source, folder, revision, os.environ, point)
            attempt = source / ".git" / f"{mac_linux.GUEST_FOLDER_RECORD_PREFIX}.retry"
            smoke = self.root / ".local/state/mac-queue/smoke-folders"
            before = fixed_registration_snapshot(self.root / "build", source, attempt, smoke)
            output, errors = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(errors):
                result = mac_linux.run_guest(request)
            self.assertEqual(result, 1)
            self.assertEqual(output.getvalue().strip(), mac_linux.run_refused_line("retry"))
            self.assertIn(f"  registration start mark: {build_folders.lease_path(folder)}", errors.getvalue())
            self.assertEqual(fixed_registration_snapshot(self.root / "build", source, attempt, smoke), before)

    @contextmanager
    def stop_guest_before(self, statement: str) -> Generator[None]:
        run_shell = mac_linux.run_shell
        interrupted = self.root / 'guest-interrupted'

        def interrupted_run(settings: mac_linux.GuestSettings, source: mac_linux.CheckoutSource,
                            bootstrap_bytes: int, armed: mac_linux.ArmedGuestAttempt) -> str:
            shell = run_shell(settings, source, bootstrap_bytes, armed)
            self.assertIn(statement, shell)
            stop = (f'read -r stopped_group _ < "/proc/$$/fd/{mac_linux.RUN_LOCK_FD}"\n'
                    + ': > "$FIXTURE_GUEST_INTERRUPT_MARK"\n'
                    + 'setsid --wait python3 -I -S "$FIXTURE_GROUP_SIGNAL" "$stopped_group" KILL\n')
            return shell.replace(statement, '\n' + stop + statement, 1)

        with (patch.object(mac_linux, 'run_shell', interrupted_run),
              patch.dict(os.environ, {'FIXTURE_GUEST_INTERRUPT_MARK': str(interrupted),
                  'FIXTURE_GROUP_SIGNAL': str(Path(process_group.__file__).resolve())})):
            yield
            self.assertTrue(interrupted.is_file(), 'The guest did not reach the interruption point')

    def assert_guest_refuses_git_worktree_redirect(self, option: Literal['core.worktree', 'GIT_WORK_TREE']) -> None:
        self.assertIsInstance(self.route(), GateRun)
        main = self.guest_home / '.claude'
        old_revision = self.git_at(main, 'rev-parse', 'HEAD')
        old_index = (main / '.git/index').read_bytes()
        external = self.root / 'external-worktree'
        external.mkdir()
        proof = 'worktree-proof.txt'
        _ = (external / proof).write_text('Keep the external file.\n')
        _ = (self.repo / proof).write_text('The incoming file.\n')
        _ = self.git('add', proof)
        _ = self.git('commit', '-qm', 'add the worktree proof file')
        _ = self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')

        if option == 'core.worktree':
            config = self.root / 'guest-global.gitconfig'
            _ = self.git_at(main, 'config', '--file', str(config), option, str(external))
            environment = {'FIXTURE_GUEST_GIT_CONFIG_GLOBAL': str(config)}
        else:
            environment = {'FIXTURE_GUEST_GIT_WORK_TREE': str(external)}

        with patch.dict(os.environ, environment):
            reason = self.not_started(self.route())

        self.assertIn(f'sets {option}', reason)
        self.assertEqual((external / proof).read_text(), 'Keep the external file.\n')
        self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD'), old_revision)
        self.assertEqual(self.git_at(main, 'rev-parse', 'origin/main'), old_revision)
        self.assertEqual((main / '.git/index').read_bytes(), old_index)
        self.assertFalse((main / proof).exists())

    def assert_guest_refuses_git_include(self, key: str, scope: str) -> None:
        self.assertIsInstance(self.route(), GateRun)
        main = self.guest_home / '.claude'
        bootstrap = main / mac_linux.BOOTSTRAP_DIR
        bootstrap.mkdir()
        _ = (bootstrap / 'old-data').write_text('Keep the earlier bootstrap.')
        old_head = self.git_at(main, 'rev-parse', 'HEAD')
        old_url = self.git_at(main, 'config', '--local', 'remote.origin.url')
        old_index = (main / '.git/index').read_bytes()
        environment: dict[str, str] = {}
        if scope == 'worktree':
            config = main / '.git/config.worktree'
        else:
            config = self.root / f'guest-{scope}.gitconfig'
            environment['FIXTURE_GUEST_GIT_CONFIG_' + scope.upper()] = str(config)
        _ = self.git_at(main, 'config', '--file', str(config), '--add', key, 'absent.gitconfig')
        _ = (self.repo / 'include-proof.txt').touch()
        _ = self.git('add', 'include-proof.txt')
        _ = self.git('commit', '-qm', 'add the include proof file')
        _ = self.git('update-ref', 'refs/remotes/origin/main', 'HEAD')

        with patch.dict(os.environ, environment):
            reason = self.not_started(self.route())

        self.assertIn('The guest Git configuration contains an include:', reason)
        self.assertIn(key.lower(), reason.lower())
        self.assertFalse(bootstrap.exists())
        self.assertEqual(self.git_at(main, 'rev-parse', 'HEAD'), old_head)
        self.assertEqual(self.git_at(main, 'rev-parse', 'refs/heads/main'), old_head)
        self.assertEqual(self.git_at(main, 'rev-parse', 'origin/main'), old_head)
        self.assertEqual(self.git_at(main, 'config', '--local', 'remote.origin.url'), old_url)
        self.assertEqual((main / '.git/index').read_bytes(), old_index)
        self.assertFalse((main / 'include-proof.txt').exists())

    def use_real_gate_report(self) -> None:
        _ = write_config_fixture(self.repo / 'config/build_targets.conf')
        runner = self.repo / 'scripts/test_times/module_run.py'
        runner.parent.mkdir()
        _ = runner.write_text(REPORT_MODULE_RUNNER, encoding='utf-8')
        self.executable(self.repo / 'scripts/lib/py', f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -B "$@"\n')

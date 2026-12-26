"""Run the common trial and production guest on a disposable gate instance."""
from __future__ import annotations

from base64 import b64encode
from collections.abc import Callable, Mapping
from datetime import datetime
from gzip import compress
import inspect
import json
import os
import shlex
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast
from enum import StrEnum
from hashlib import file_digest, sha256
import math
import re
import subprocess
import threading
import time

from scripts.aws_target import style_tools
from scripts.aws_target.spot_notice import SPOT_NOTICE_PREFIX as SPOT_NOTICE_PREFIX
from scripts.lib.process_group import process_group_signal_source
from scripts.lib.python_startup import runtime_test_proof, sitecustomize as python_startup
from scripts.production.gate_routes import GateJobKind, GateJobResult, GateRun, SuiteMode

if TYPE_CHECKING:
    from scripts.test_times import gate_record, module_run


def aws_module_tool_profile(repo: Path) -> module_run.ModuleToolProfile | module_run.UnknownModuleInput:
    """Read the AWS tool profile after the guest prepares the gate tools."""
    from scripts.test_times import module_run

    paths = tuple(os.environ.get("GATE_NIX_TOOL_PROFILE", "").split())
    controller = os.environ.get("GATE_CONTROLLER_INPUTS", "").split()
    if len(controller) != 2:
        return module_run.UnknownModuleInput.UNKNOWN
    return module_run.read_module_tool_profile(repo, module_run.ModuleHostKind.AWS, nix_profile=paths,
                                               controller=module_run.ControllerInputs(*controller))



class TrialVariant(StrEnum):
    BASE = 'base'
    CHANGED = 'changed'


RUN_FIELDS = {'module', 'variant', 'round', 'cpu_s', 'peak_mib', 'wall_s', 'status', 'tests',
              'failures', 'errors', 'instance_type', 'box'}


def validate_paired_result(row: dict[str, object], request: dict[str, object], instance: str) -> None:
    """Validate the task identity and each measured sample."""
    from scripts.aws_target import ledger
    for key in ('attempt', 'commit', 'tree', 'base', 'changed', 'module', 'rounds'):
        if row.get(key) != request[key]:
            raise ValueError('The paired result differs from ' + key)
    seen: set[tuple[str, int]] = set()
    for sample in ledger.rows(row, 'runs'):
        if set(sample) != RUN_FIELDS or sample['module'] != request['module']:
            raise ValueError('The paired sample has different fields or module')
        variant = TrialVariant(ledger.text(sample, 'variant'))
        number = ledger.instant(sample, 'round')
        if not 1 <= number <= ledger.instant(request, 'rounds') or (variant, number) in seen:
            raise ValueError('The paired sample has a duplicate or invalid round')
        seen.add((variant, number))
        if type(sample['status']) is not int:
            raise ValueError('The paired status must be an integer')
        for field in ('cpu_s', 'peak_mib', 'wall_s', 'tests', 'failures', 'errors'):
            value = sample[field]
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError('The paired sample has an invalid ' + field)
            if field in ('tests', 'failures', 'errors') and type(value) is not int:
                raise ValueError('The paired count must be an integer')
        if sample['box'] not in ('', instance):
            raise ValueError('The paired sample has a different box')
        sample['box'] = instance
    if row.get('verdict') not in ('pass', 'fail', 'error'):
        raise ValueError('The paired result has no verdict')


def validate_cargo_result(row: dict[str, object], task: dict[str, object]) -> None:
    from scripts.aws_target import ledger
    from scripts.aws_target.gpu_command_policy import nextest_allows_empty
    from scripts.aws_target.gpu_trial_records import string_list
    for key in ('attempt', 'commit', 'tree', 'cargo_commit', 'cargo_tree', 'arguments', 'nextest_version'):
        if row.get(key) != task[key]:
            raise ValueError('The Cargo result differs from ' + key)
    for key in ('preparation_s', 'build_s', 'test_s', 'gate_s', 'memory_peak_bytes'):
        value = row[key]
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value < 0:
            raise ValueError('Invalid Cargo measurement for ' + key)
    crates = ledger.mapping(row['crates'])
    for key in ('passed', 'failed', 'skipped'):
        counts = [ledger.mapping(item)[key] for item in crates.values()]
        if (any(type(count) is not int or count < 0 for count in counts)
                or type(row[key]) is not int or sum(cast(list[int], counts)) != row[key]):
            raise ValueError('Invalid Cargo count for ' + key)
    code = row['exit_code']
    if type(code) is int:
        if row['verdict'] == 'pass' and code == 0 and not row['failed'] and (
                row['passed'] or nextest_allows_empty(string_list(task['arguments']))):
            return
        if row['verdict'] == 'fail' and (code == 101 or (code == 100 and row['failed'])):
            return
    raise ValueError('The Cargo result has no consistent verdict')


# The candidate supplies the supervisor for both tested trees.
PAIRED_GUEST = r'''from pathlib import Path
import math, signal, tempfile
from scripts.production.gate import process_memory_mib, test_module_environment


def paired_trial():
    rows = []
    reply = {key: gate_request[key] for key in ('attempt', 'commit', 'tree', 'base', 'changed', 'module', 'rounds')}
    reply.update(timestamps, runs=rows, gate_s=0, verdict='error')
    started = time.monotonic()
    active = None
    adopt_descendants()
    log = root / 'gate.log'
    def upload():
        with tempfile.TemporaryFile(dir=root) as filtered:
            collect_gate_log(filtered)
            put('log', source=filtered)
    try:
        trees = {variant: root / variant for variant in ('base', 'changed')}
        (root / 'measure').touch()
        with (root / 'upload.lock').open('a') as lock:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
            for round_number in range(gate_request['rounds'] + 1):
                warming = round_number == 0
                variants = ('base', 'changed') if warming or round_number % 2 else ('changed', 'base')
                remaining = gate_request['expires'] - time.time() - gate_request['delivery_s']
                budget = min(gate_request['module_time_limit_s'], max(0, remaining / (2 * (gate_request['rounds'] - round_number + 1))))
                for variant in variants:
                    stage('warm-up ' + variant if warming else f"round {round_number} of {gate_request['rounds']} {variant}")
                    upload()
                    repo = trees[variant]
                    expected = root.absolute() / variant
                    if repo.absolute() != expected or repo.resolve() != expected:
                        raise ValueError(f"Cannot reset {repo}: expected the checkout at {expected} without links")
                    top = subprocess.run(['git', '-C', str(repo), 'rev-parse', '--show-toplevel'], capture_output=True)
                    if top.returncode or os.fsdecode(top.stdout.removesuffix(b'\n')) != str(expected):
                        raise ValueError(f"Cannot reset {repo}: Git must report {expected} as the working tree root")
                    subprocess.run(['git', '-C', str(repo), 'reset', '--hard'], check=True, capture_output=True)
                    subprocess.run(['git', '-C', str(repo), 'clean', '-fdx', '-e', '__pycache__/'], check=True, capture_output=True)
                    with tempfile.TemporaryDirectory(dir=root) as temporary:
                        work = Path(temporary)
                        environment = test_module_environment(work, dict(os.environ))
                        environment = module_path(environment, Path('scripts') / gate_request['module'], variant)
                        if warming:
                            environment.pop('TEST_TIMES_OUT', None)
                        environment['CONF_DIR'] = str(repo / 'config')
                        home = work / 'home'
                        (home / '.claude').mkdir(parents=True)
                        (home / '.claude/config').symlink_to(repo / 'config', target_is_directory=True)
                        (home / '.claude/scripts').symlink_to(repo / 'scripts', target_is_directory=True)
                        environment['HOME'] = str(home)
                        folder, name = gate_request['module'].rsplit('/', 1)
                        row = dict(module=gate_request['module'], variant=variant, round=round_number,
                                   cpu_s=None, peak_mib=None, wall_s=None, status=124,
                                   tests=None, failures=None, errors=None,
                                   instance_type=links['instance_type'], box='')
                        (work / 'output').touch()
                        if budget > 0:
                            before = time.monotonic()
                            with (work / 'output').open('wb') as output:
                                active = subprocess.Popen(['python3', 'scripts/test_times/module_run.py', 'scripts/' + folder, name],
                                    cwd=repo, env=environment, stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
                                peak = 0.0
                                timed_out = False
                                try:
                                    while active.poll() is None:
                                        if not warming:
                                            peak = max(peak, process_memory_mib({active.pid}).get(active.pid, 0.0))
                                        remaining = budget - (time.monotonic() - before)
                                        if remaining <= 0:
                                            timed_out = True
                                            send_process_group(active.pid, signal.SIGKILL)
                                            break
                                        try:
                                            active.wait(timeout=min(0.02, remaining))
                                        except subprocess.TimeoutExpired:
                                            pass
                                    status = active.wait()
                                    row.update(status=124 if timed_out else status, peak_mib=peak)
                                finally:
                                    group = active.pid
                                    try:
                                        send_process_group(group, signal.SIGKILL)
                                    except ProcessLookupError:
                                        pass
                                    active.wait()
                                    while True:
                                        try:
                                            os.waitpid(-group, 0)
                                        except ChildProcessError:
                                            break
                                    active = None
                        timing = work / 'test-times.json'
                        if not warming and timing.exists():
                            measured = json.loads(timing.read_text())
                            for field, source in (('cpu_s', 'cpu_s'), ('wall_s', 'wall_s'), ('tests', 'tests_run'),
                                                  ('failures', 'failures'), ('errors', 'errors')):
                                value = measured[source]
                                if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                                    raise ValueError('The timing output has an invalid ' + source)
                                if field in ('tests', 'failures', 'errors') and type(value) is not int:
                                    raise ValueError('The timing count must be an integer')
                                row[field] = value
                        if not warming:
                            rows.append(row)
                        with log.open('a') as output:
                            output.write((work / 'output').read_text(errors='replace') + '\n')
                            if not warming:
                                output.write(json.dumps(row) + '\n')
        stage('finish')
        reply['verdict'] = 'pass' if len(rows) == 2 * gate_request['rounds'] and all(row['status'] == 0 and row['tests'] is not None for row in rows) else 'fail'
    except BaseException:
        reply['error'] = traceback.format_exc()
        with log.open('a') as output:
            output.write(reply['error'])
    finally:
        log_box_end(root)
        if active is not None:
            send_process_group(active.pid, signal.SIGKILL)
            active.wait()
        reply['gate_s'] = time.monotonic() - started
        try:
            wait_for_metadata(root)
            upload()
        except Exception as error:
            reply['log_error'] = str(error)
    return reply

result.clear()
result.update(paired_trial())
'''


BOX_CURL_RETRY = ('--retry', '2', '--retry-all-errors', '--retry-delay', '1')
# A file path lets curl get the content length and rewind the body for retries.
BOX_LOG_UPLOAD = ('--header', 'Content-Type: application/x-www-form-urlencoded', '--upload-file', '/proc/self/fd/0')
# The NixOS system profile has Perl before the gate prepares its tools.
GATE_RECORD_FILTER = r'''use strict;
use warnings;
binmode STDIN;
binmode STDOUT;
open my $secret_file, '<:raw', shift @ARGV or die "Cannot open the transfer secrets: $!\n";
my (%seen, @secrets);
while (my $url = <$secret_file>) {
    chomp $url;
    next unless length $url;
    my $query = $url;
    $query =~ s/^[^?]*\?//;
    $query =~ s/#.*//;
    for my $secret ($url, $query) {
        push @secrets, $secret if length($secret) && !$seen{$secret}++;
    }
}
@secrets = sort { length($b) <=> length($a) } @secrets;
my @patterns = map { qr/\Q$_\E/ } @secrets;
my @tails = map { '' } @secrets;

sub redact {
    my ($block, $end) = @_;
    for my $i (0 .. $#patterns) {
        my $pattern = $patterns[$i];
        my @parts = split $pattern, $tails[$i] . $block, -1;
        my $tail = pop(@parts) // '';
        # Keep only bytes that can start a match in the next block.
        my $emit = $end ? length($tail) : length($tail) - length($secrets[$i]) + 1;
        $emit = 0 if $emit < 0;
        push @parts, substr($tail, 0, $emit, '');
        $tails[$i] = $tail;
        $block = join '[URL removed]', @parts;
    }
    print $block or die "Cannot write the filtered record: $!\n";
}

my $last = '';
for my $path (@ARGV) {
    my $input;
    if ($path eq '-') {
        $input = \*STDIN;
    } else {
        open $input, '<:raw', $path or die "Cannot open the gate log: $!\n";
    }
    while (1) {
        my $size = read $input, my $block, 65536;
        die "Cannot read the gate log: $!\n" unless defined $size;
        last unless $size;
        $last = substr($block, -1);
        redact($block, 0);
    }
}
redact(length($last) && $last ne "\n" ? "\n" : '', 1);
close STDOUT or die "Cannot close the filtered record: $!\n";
'''


def signed_urls(links: Mapping[str, object]) -> tuple[str, ...]:
    return tuple(link for link in links.values() if isinstance(link, str)
                 and link.startswith(('http://', 'https://')) and link.partition('?')[2].partition('#')[0])


class GuestTransferFailed(RuntimeError):
    pass


GUEST_TRANSFERS = f'''import json, os, subprocess, tempfile, time
from collections.abc import Mapping
from contextlib import contextmanager
{inspect.getsource(signed_urls)}
{inspect.getsource(GuestTransferFailed)}
gate_record_filter = {GATE_RECORD_FILTER!r}
# The controller validates the suite mode before it sends the request.
transfer_retries = {BOX_CURL_RETRY!r} if gate_request.get('task') != 'paired' and 'mode' in gate_request else ()
log_upload_arguments = {BOX_LOG_UPLOAD!r}
''' + r'''secret_file = root / 'transfer-secrets'
try:
    descriptor = os.open(secret_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
except FileExistsError:
    pass
else:
    with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
        for secret in signed_urls(links):
            output.write(secret + '\n')
def safe_gate_record(content, *, files=(), output=subprocess.PIPE):
    return subprocess.run(['perl', '-e', gate_record_filter, str(secret_file), *files, '-'],
                          input=content, stdout=output, check=True).stdout
def collect_gate_log(output, footer=b''):
    files = tuple(path for path in (root / 'boot.log', root / 'gate.log', root / 'timeline.log') if path.exists())
    safe_gate_record(footer, files=files, output=output)
    output.seek(0)
def stage(name):
    try:
        with (root / 'boot.log').open('a') as output:
            output.write(time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()) + ' stage=' + name + '\n')
    except OSError:
        pass
@contextmanager
def timed(record, name):
    record[name + '_started_at'] = time.time()
    try:
        yield
    finally:
        record[name + '_finished_at'] = time.time()
@contextmanager
def transfer_command(name, arguments):
    with tempfile.NamedTemporaryFile(mode='w', dir=root, encoding='utf-8') as config:
        config.write('url = ' + json.dumps(links[name]) + '\n')
        config.flush()
        yield ['curl', '--disable', '--config', config.name, '--fail', '--silent',
               '--write-out', '%{http_code}', *transfer_retries, *arguments]
def check_transfer(stage, name, returncode, status):
    if returncode:
        http = status.decode() if len(status) == 3 and status.isdigit() else '000'
        raise GuestTransferFailed(f'{stage} {name} failed (curl exit {returncode}, HTTP {http})')
def transfer(stage, name, arguments, *, content=None, source=None):
    try:
        with transfer_command(name, arguments) as command:
            answer = subprocess.run(command, input=content, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        raise GuestTransferFailed(f'{stage} {name} failed (curl could not run)') from None
    check_transfer(stage, name, answer.returncode, answer.stdout)
def get_arguments(destination):
    return ['--max-time', '60', '-o', str(destination)]
def get(name, destination):
    transfer('GET', name, get_arguments(destination))
def put(name, content=None, *, source=None):
    body_arguments = log_upload_arguments if source is not None else ('--data-binary', '@-')
    transfer('PUT', name, ['--max-time', '30', '-X', 'PUT', *body_arguments, '-o', '/dev/null'],
             content=safe_gate_record(content) if content is not None else None, source=source)
'''


CANDIDATE_GUEST = r'''import contextlib, json, os, pathlib, subprocess, threading, time, traceback
def run_test_suites(*args, **options):
    # Import checks also use test_module_environment. Select the path at job launch.
    start = gate_runner.start_gate_job
    def launch(suite, path, argv, repo, environment, log, **job):
        if job.get('kind', gate_runner.GateJobKind.TEST_MODULE) is gate_runner.GateJobKind.TEST_MODULE:
            environment = module_path(environment, path.relative_to(repo))
        return start(suite, path, argv, repo, environment, log, **job)
    gate_runner.start_gate_job = launch
    try:
        return gate_runner.run_suites(*args, **options)
    finally:
        gate_runner.start_gate_job = start

def busy_cpu_seconds():
    ticks = list(map(int, pathlib.Path('/proc/stat').read_text().splitlines()[0].split()[1:9]))
    return (sum(ticks) - ticks[3] - ticks[4] - ticks[7]) / os.sysconf('SC_CLK_TCK')
def sample_memory():
    try:
        fields = dict(line.split(':', 1) for line in pathlib.Path('/proc/meminfo').read_text().splitlines())
        used = (int(fields['MemTotal'].split()[0]) - int(fields['MemAvailable'].split()[0])) * 1024
        result['memory_peak_bytes'] = max(result['memory_peak_bytes'] or 0, used)
    except (OSError, ValueError, KeyError):
        pass
def monitor_memory(stop):
    while True:
        sample_memory()
        if stop.wait(2):
            return
memory_stop = threading.Event()
memory_thread = None
cpu_started = None
try:
    repo = root / 'repo'
    from scripts.production import gate as gate_runner
    from scripts.lib import build_folders, cancellation, conf
    timings = {}
    if 'module_seconds' in links:
        get('module_seconds', root / 'module_seconds.json')
        timings = json.loads((root / 'module_seconds.json').read_text())
    result['tools_ready_at'] = time.time()
    result['module_time_limit_s'] = links['module_time_limit_s']
    result['vcpus'] = os.cpu_count() or 1
    sample_memory()
    memory_thread = threading.Thread(target=monitor_memory, args=(memory_stop,), daemon=True)
    cancellation.start_masked_thread(memory_thread)
    stage('tests start')
    # The gate runs in this process, so its pid is the pid of the Builds page row.
    try:
        with (root / 'boot.log').open('a') as output:
            output.write(f'gate_pid={os.getpid()}\n')
    except OSError:
        pass
    # The producer, List 542 choice c: the box suites stay in memory; its root disk is too slow for them.
    suite_location = gate_runner.GateBoxParent(build_folders.configured_gate_root())
    with log.open('w') as output, contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
        cpu_started = busy_cpu_seconds()
        result['gate_started_at'] = time.time()
        settings_path = repo / 'config' / 'cloud_gate.conf'
        settings = conf.read(settings_path)
        # A size trial can use a checkout without cloud gate settings.
        memory_stop_setting = (gate_runner.BoxModuleMemoryStop(settings.number('gate_box_module_memory_gib'))
                               if links.get('production') or settings_path.exists()
                               else gate_runner.NoBoxModuleMemoryStop.DISABLED)
        machine = gate_runner.WholeMachine(timings, module_memory_stop=memory_stop_setting)
        if links.get('production'):
            # The gate stops before the box life ends, so a hung module gives a red result that names it.
            # The margin comes from the tested checkout, so the controller of an older main sends no new link.
            margin_s = settings.number('result_margin_s')
            life_s = max(0.0, float(links['expires']) - time.time() - margin_s)
            history_s = float(links.get('gate_time_limit_s', 0))
            history_sets_deadline = 0 < history_s <= life_s
            deadline_s = history_s if history_sets_deadline else life_s
            recording = gate_request.get('record_used_reads') is True
            if recording:
                from scripts.test_times.module_run import RECORD_USED_READS
                os.environ[RECORD_USED_READS] = '1'
            import_options = {}
            if 'imports' in gate_request:
                from scripts.production.gate_modules import read_import_paths
                import_options['imports'] = read_import_paths(gate_request['imports'])
            gate = run_test_suites(repo, gate_runner.box_type_dirs(gate_request.get('type_dirs', ()),
                                                                          gate_request.get('type_checker', '')),
                                        full=gate_request.get('full', False), machine=machine,
                                        fail_fast=gate_request.get('fail_fast') is True,
                                        suite_location=suite_location,
                                        time_limit=gate_runner.gate_record.GateTimeLimit(deadline_s),
                                        module_time_limit_s=links['module_time_limit_s'],
                                        selected=gate_runner.SelectedModules(tuple(gate_request['modules'])),
                                        mode=gate_runner.SuiteMode(links['mode']), **import_options)
            result['history_limit_stopped'] = history_sets_deadline and bool(gate.time_limit_report)
            if gate.time_limit_report:
                deadline = 'history limit' if history_sets_deadline else 'request lifetime'
                print(f'Gate stopped at the {deadline}.', flush=True)
            if recording:
                measured = [job.times for job in gate.jobs if isinstance(job.times, dict)]
                print(f"used reads: recorded for {sum('used_reads' in times for times in measured)} "
                      + f'of {len(measured)} modules', flush=True)
        else:
            gate = run_test_suites(repo, full=True, machine=machine,
                                        suite_location=suite_location,
                                        module_time_limit_s=links['module_time_limit_s'])
        result['max_running_jobs'] = getattr(gate, 'max_jobs', result['vcpus'])
        if links.get('production'):
            result['record'] = completion_record(gate, links['attempt'], links['commit'], links['tree'], os.uname().nodename,
                                                 result['gate_started_at'], time.time(), links['mode'],
                                                 split=gate_request.get('split') is True)
            dirty = gate_request['dirty_paths']
            result['record'].update(head=gate_request['head'], dirty=bool(dirty), dirty_paths=dirty,
                                    dirty_path_count=len(dirty))
            result.update(attempt=links['attempt'], commit=links['commit'], tree=links['tree'],
                          host=os.uname().nodename, gate=encode_run(gate))
        result['gate_finished_at'] = time.time()
        cpu_finished = busy_cpu_seconds()
    with timed(result, 'result_summary'):
        result['verdict'] = 'pass' if gate.passed else 'fail'
        result['modules'] = []
        for job in gate.jobs:
            measured = job.times if isinstance(job.times, dict) else {}
            result['tests'] += measured.get('tests_run', 0)
            result['skips'] += measured.get('skipped', 0)
            name = job.suite + '/' + job.module
            result['modules'].append({'module': name, 'status': job.returncode, 'tests': measured.get('tests_run', 0),
                                      'skips': measured.get('skipped', 0), 'seconds': job.seconds, 'stopped': bool(job.killed_for)})
            if job.returncode:
                result['failed_modules'].append(name)
except BaseException:
    if 'gate_started_at' in result:
        result['gate_finished_at'] = time.time()
        cpu_finished = busy_cpu_seconds()
    result['verdict'] = 'error'
    result['error'] = traceback.format_exc()
    with log.open('a') as output:
        output.write(result['error'])
finally:
    if cpu_started is not None:
        if 'gate_finished_at' not in result:
            result['gate_finished_at'] = time.time()
            cpu_finished = busy_cpu_seconds()
        result['gate_s'] = result['gate_finished_at'] - result['gate_started_at']
        result['busy_cpu_s'] = cpu_finished - cpu_started
        result['cpu_use_percent'] = 100 * result['busy_cpu_s'] / max(0.001, result['vcpus'] * result['gate_s'])
    if memory_thread is not None:
        memory_stop.set()
        memory_thread.join()
        sample_memory()
'''


def module_path(root: Path, links: dict[str, object], request: dict[str, object],
                environment: dict[str, str], module: Path, variant: str = 'changed') -> dict[str, str]:
    if style_tools.STYLE not in links or (variant == 'base' and request.get('style_base_missing')):
        return environment
    name = style_tools.BASE if variant == 'base' and style_tools.BASE in links else style_tools.STYLE
    folder = root / name
    result = {**environment, 'PATH': str(folder) + os.pathsep + environment['PATH']}
    if module.is_relative_to('scripts/style'):
        binary = str(folder / style_tools.PROGRAM)
        result.update(STYLE_READER_BINARY=binary, STYLE_TEST_FINDING_BINARY=binary)
    return result


def run_guest(root: Path, links: dict[str, object], result: dict[str, object]) -> None:
    """Run the verified candidate with its own suite and record code."""
    request = (cast(dict[str, object], json.loads((root / 'request.json').read_text()))
               if links.get('production') else {})
    from functools import partial
    namespace: dict[str, object] = {
        'module_path': partial(module_path, root, links, request),
        'root': root, 'links': links, 'result': result, 'log': root / 'gate.log', 'gate_request': request,
        'encode_run': encode_run, 'completion_record': completion_record,
    }
    exec(GUEST_TRANSFERS, namespace)
    if request.get('task') == 'paired':
        from scripts.lib.descendants import adopt_descendants
        from scripts.lib.process_group import send_process_group
        namespace.update(
            timestamps={key: result[key] for key in ('nix_ready_at', 'user_data_started_at',
                       'kernel_boot_at', 'instance_running_at') if key in result},
            adopt_descendants=adopt_descendants, send_process_group=send_process_group,
            log_box_end=log_box_end, wait_for_metadata=wait_for_metadata)
        exec('import json, os, subprocess, sys, time, traceback\n' + PAIRED_GUEST, namespace)
        return
    exec(CANDIDATE_GUEST, namespace)


class GuestSourceRejected(ValueError):
    pass


def restore_current_files(root: Path, links: Mapping[str, str], request: dict[str, object],
                          get: Callable[[str, Path], None], *, cargo_source: bool = False) -> Path:
    """Verify the source and check out the requested trees."""
    repo = root / 'repo'
    package = root / 'current-files.pack'

    def git(path: Path, *arguments: str) -> str:
        return subprocess.check_output(['git', '-C', str(path), *arguments], text=True).strip()

    def verify(commit: str, tree: str) -> None:
        if (git(repo, 'rev-parse', '--verify', commit + '^{commit}') != commit
                or git(repo, 'rev-parse', '--verify', commit + '^{tree}') != tree):
            raise GuestSourceRejected('GuestSourceRejected: the requested commit or tree differs')

    try:
        if not cargo_source and not links.get('origin', '').strip():
            raise GuestSourceRejected('GuestSourceRejected: missing origin URL')
        origin_main = str(request['origin_main'])
        revisions: dict[str, tuple[str, str]] = {}
        if request.get('task') == 'paired':
            for variant in ('base', 'changed'):
                revision = request[variant]
                if not isinstance(revision, dict):
                    raise GuestSourceRejected('GuestSourceRejected: the paired revision is invalid')
                identity = cast(dict[str, object], revision)
                revisions[variant] = (str(identity['commit']), str(identity['tree']))
            if revisions['changed'] != (links['commit'], links['tree']):
                raise GuestSourceRejected('GuestSourceRejected: the paired candidate differs')
        else:
            revisions['repo'] = (links['commit'], links['tree'])

        object_format = 'sha256' if len(origin_main) == 64 else 'sha1'
        commits = dict.fromkeys((origin_main, *(commit for commit, _ in revisions.values())))
        if any(len(commit) != len(origin_main) or not re.fullmatch('[0-9a-f]{40}|[0-9a-f]{64}', commit)
               for commit in commits):
            raise GuestSourceRejected('GuestSourceRejected: an invalid commit id')
        shallow = ''.join(commit + '\n' for commit in commits)

        get('source', package)
        with package.open('rb') as stream:
            if file_digest(stream, 'sha256').hexdigest() != links['source_sha256']:
                raise GuestSourceRejected('GuestSourceRejected: source checksum differs')
            _ = stream.seek(0)
            repo.mkdir()
            _ = git(repo, 'init', '-q', '--object-format=' + object_format)
            _ = (repo / '.git/shallow').write_text(shallow)
            _ = subprocess.run(['git', '-C', str(repo), 'index-pack', '--stdin', '--strict'],
                               stdin=stream, stdout=subprocess.DEVNULL, check=True)

        verify(origin_main, str(request['origin_main_tree']))
        for commit, tree in revisions.values():
            verify(commit, tree)
        for name, (commit, _) in revisions.items():
            checkout = root / name
            if checkout != repo:
                checkout.mkdir()
                _ = git(checkout, 'init', '-q', '--object-format=' + object_format)
                # Share the objects and preserve the shallow history in each checkout.
                _ = (checkout / '.git/objects/info/alternates').write_text(str(repo.resolve() / '.git/objects') + '\n')
                _ = (checkout / '.git/shallow').write_text(shallow)
            if not cargo_source:
                _ = git(checkout, 'remote', 'add', '--', 'origin', links['origin'])
            _ = git(checkout, 'update-ref', 'refs/remotes/origin/main', origin_main)
            _ = git(checkout, 'checkout', '--detach', commit)
        return root / 'changed' if request.get('task') == 'paired' else repo
    except GuestTransferFailed as error:
        raise GuestSourceRejected(f'GuestSourceRejected: {error}') from error
    except (OSError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        raise GuestSourceRejected('GuestSourceRejected: the requested source could not be restored') from error
    finally:
        package.unlink(missing_ok=True)


CURRENT_FILES_GUEST_SOURCE = (
    'import re\nfrom collections.abc import Callable, Mapping\nfrom hashlib import file_digest\nfrom pathlib import Path\n'
    + 'from typing import cast\n' + inspect.getsource(GuestSourceRejected) + '\n'
    + inspect.getsource(restore_current_files))


_SOURCE_COPY_SUPERVISOR = process_group_signal_source() + r'''
from contextlib import ExitStack, suppress
import ctypes, os, pathlib, selectors, signal, subprocess, sys, tempfile
from signal import signal as set_supervisor_handler

PR_SET_CHILD_SUBREAPER = 36

def stop_group(process):
    with suppress(ProcessLookupError):
        send_process_group(process.pid, signal.SIGKILL)
    status = process.wait()
    with suppress(ChildProcessError):
        while True:
            os.waitpid(-process.pid, 0)
    return status

def boot_with_source(bootstrap, *, image_tools):
    # Reap any descendants that the copy leaves when its process group stops.
    if ctypes.CDLL(None, use_errno=True).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    root = pathlib.Path(os.environ['box_dir'])
    source_path = os.environ['PATH']
    if not image_tools:
        # Use the same order as the links that populate the tool profile.
        pinned = [folder for folder in source_path.split(os.pathsep) if folder.startswith('/nix/store/')]
        source_path = os.pathsep.join([*pinned, source_path])
    with ExitStack() as stack:
        watch = stack.enter_context(selectors.DefaultSelector())
        ready, joined = os.pipe()
        cancel, cancel_copy = os.pipe()
        signal_read, signal_write = os.pipe2(os.O_NONBLOCK)
        for fd in (ready, joined, cancel, cancel_copy, signal_read, signal_write):
            stack.callback(os.close, fd)
        stack.callback(signal.set_wakeup_fd, signal.set_wakeup_fd(signal_write))
        previous_handler = set_supervisor_handler(signal.SIGTERM, lambda *_: None)
        stack.callback(set_supervisor_handler, signal.SIGTERM, previous_handler)
        state = stack.enter_context(tempfile.TemporaryFile(dir=root))
        script = stack.enter_context(tempfile.TemporaryFile(dir=root))
        script.write(bootstrap)
        script.seek(0)
        copy = boot = None
        try:
            copy = subprocess.Popen(['runuser', '-u', 'gate-trial', '--', 'env', 'HOME=/home/gate-trial',
                                     'PATH=' + source_path, sys.executable, '-', '--copy-source'],
                                    stdin=script, stdout=state, start_new_session=True)
            descriptors = (ready, state.fileno(), cancel_copy)
            env = dict(os.environ, GATE_SOURCE_COPY=' '.join(map(str, descriptors)))
            boot = subprocess.Popen(sys.argv[1:], env=env, pass_fds=descriptors, start_new_session=True)
            # Wait for a child, a guest cancellation byte, or SIGTERM.
            copy_fd = os.pidfd_open(copy.pid)
            stack.callback(os.close, copy_fd)
            boot_fd = os.pidfd_open(boot.pid)
            stack.callback(os.close, boot_fd)
            watch.register(copy_fd, selectors.EVENT_READ, 'copy')
            watch.register(boot_fd, selectors.EVENT_READ, 'boot')
            watch.register(cancel, selectors.EVENT_READ, 'cancel')
            watch.register(signal_read, selectors.EVENT_READ, 'signal')
            while True:
                events = watch.select()
                if any(key.data == 'signal' for key, _ in events):
                    return 128 + signal.SIGTERM
                for key, _ in events:
                    if key.data == 'boot':
                        status = stop_group(boot)
                        return status if status >= 0 else 128 - status
                    if copy.returncode is None:
                        status = stop_group(copy)
                        state.seek(0)
                        os.write(joined, str(status).encode() + b'\n')
                        # The guest may continue only after the copy group has stopped.
                        watch.unregister(copy_fd)
                        watch.unregister(cancel)
        finally:
            if copy is not None and copy.returncode is None:
                stop_group(copy)
            if boot is not None and boot.returncode is None:
                stop_group(boot)

'''


_SOURCE_COPY_GUEST = r'''def copy_source(record):
    repo = root / 'repo'
    with timed(record, 'source_clone'):
        subprocess.run(['git', 'clone', gate_request['clone_url'], str(repo)], check=True)
    if links.get('source'):
        with timed(record, 'source_bundle_get'):
            get('source', root / 'source.bundle')
        with timed(record, 'source_bundle_fetch'):
            subprocess.run(['git', '-C', str(repo), 'fetch', str(root / 'source.bundle'), links['commit']], check=True)

class GuestSourceCopyFailed(RuntimeError):
    pass

def source_copy_reply(*, cancel=False):
    descriptors = os.environ.pop('GATE_SOURCE_COPY', '')
    if not descriptors:
        return None
    read_fd, state_fd, cancel_fd = map(int, descriptors.split())
    with os.fdopen(read_fd, 'rb') as ready, os.fdopen(state_fd, 'rb') as state, os.fdopen(cancel_fd, 'wb') as request:
        if cancel:
            request.write(b'cancel')
            request.flush()
        status = int(ready.readline())
        if cancel:
            return None
        if status:
            raise GuestSourceCopyFailed(f'The source copy exited with status {status}')
        try:
            return json.load(state)
        except json.JSONDecodeError:
            raise GuestSourceCopyFailed(f'The source copy exited with status {status} without its record') from None

def join_source_copy():
    source = source_copy_reply()
    if source is None:
        copy_source(result)
        return
    result.update(source['timestamps'])
    if source['error']:
        raise GuestSourceCopyFailed(source['error'])

if sys.argv[1:] == ['--copy-source']:
    with os.fdopen(os.dup(1), 'w') as state:
        os.dup2(2, 1)
        copied = {}
        error = ''
        try:
            copy_source(copied)
        except Exception:
            error = safe_gate_record(traceback.format_exc().encode()).decode()
        json.dump({'timestamps': copied, 'error': error}, state)
    sys.exit(0)
'''


BOX_FACT_LOG = r'''box_fact() {
    label=$1
    shift
    if value=$("$@" 2>/dev/null) && [ -n "$value" ]; then
        printf '%s=%s\n' "$label" "$value"
    else
        printf '%s=unavailable\n' "$label"
    fi
}
'''

BOX_USAGE_LOG = BOX_FACT_LOG + r'''box_usage() {
    box_fact "box_$1 cpu_ticks" awk '$1 == "cpu" && NF >= 9 {
        for (i=2; i<=9; i++) if ($i !~ /^[0-9]+$/) exit
        printf "user=%s nice=%s system=%s idle=%s iowait=%s irq=%s softirq=%s steal=%s\n", $2,$3,$4,$5,$6,$7,$8,$9
        exit
    }' "$2/stat"
    box_fact "box_$1 swap_total_kib" awk '$1 == "SwapTotal:" && $2 ~ /^[0-9]+$/ && $3 == "kB" {print $2; exit}' "$2/meminfo"
}
'''


def box_metadata_log() -> str:
    """Keep the boot log lock until the metadata facts reach the log."""
    return BOX_FACT_LOG + r'''(
    read_box_metadata() {
        metadata=http://169.254.169.254/latest
        metadata_token=$(curl --disable --noproxy '*' --silent --fail --max-time 2 -X PUT \
            -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' "$metadata/api/token") || metadata_token=
        read_metadata() {
            [ -n "$metadata_token" ] || return 1
            curl --disable --noproxy '*' --silent --fail --max-time 2 \
                -H "X-aws-ec2-metadata-token: $metadata_token" "$metadata/meta-data/$1"
        }
        ami_hash() {
            ami=$(read_metadata ami-id) && [ -n "$ami" ] || return 1
            hash=$(printf '%s' "$ami" | sha256sum) || return 1
            printf '%.12s\n' "$hash"
        }
        facts=$(
            box_fact 'box_start instance_life_cycle' read_metadata instance-life-cycle
            box_fact 'box_start instance_type' read_metadata instance-type
            box_fact 'box_start availability_zone_id' read_metadata placement/availability-zone-id
            box_fact 'box_start ami_hash' ami_hash
        )
        printf '%s\n' "$facts"
    }
    flock -x 8 || exit
    read_box_metadata </dev/null >&8 &
) 8>> "$box_dir/boot.log" || :
'''


def box_start_log() -> str:
    """Read local box facts before the first log upload."""
    return r'''(
    cpu_fact() {
        awk -F: -v name="$1" '$1 ~ ("^" name "[[:space:]]*$") {
            sub(/^[^:]*:[[:space:]]*/, "")
            if (length($0)) {print; exit}
        }' /proc/cpuinfo
    }
    kernel_cmdline() {
        awk '{
            for (i=1; i<=NF; i++) {
                if ($i ~ /(ami|i)-[[:xdigit:]]{8}/ || $i ~ /(^|[^0-9])[0-9]{12}([^0-9]|$)/) $i="<id>"
            }
            if (NF) print
        }' /proc/cmdline
    }
    cpu_idle_states() {
        sep=
        for path in /sys/devices/system/cpu/cpu0/cpuidle/state*/name; do
            [ -f "$path" ] || continue
            state=$(cat "$path" 2>/dev/null) && [ -n "$state" ] || state=unavailable
            printf '%s%s' "$sep" "$state"
            sep=' '
        done
    }
    cpu_vulnerabilities() {
        sep=
        for path in /sys/devices/system/cpu/vulnerabilities/*; do
            [ -f "$path" ] || continue
            value=$(cat "$path" 2>/dev/null) && [ -n "$value" ] || value=unavailable
            printf '%s%s=%s' "$sep" "${path##*/}" "$value"
            sep='; '
        done
    }
    box_fact 'box_start cpu_model' cpu_fact 'model name'
    box_fact 'box_start microcode' cpu_fact microcode
    box_fact 'box_start cpu_mhz' cpu_fact 'cpu MHz'
    box_fact 'box_start kernel_release' uname -r
    box_fact 'box_start kernel_cmdline' kernel_cmdline
    box_usage start /proc
    box_fact 'box_start cpufreq_driver' cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_driver
    box_fact 'box_start cpufreq_governor' cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor
    box_fact 'box_start cpuidle_driver' cat /sys/devices/system/cpu/cpuidle/current_driver
    box_fact 'box_start cpuidle_states' cpu_idle_states
    box_fact 'box_start cpu_vulnerabilities' cpu_vulnerabilities
    box_fact 'box_start transparent_hugepage_enabled' cat /sys/kernel/mm/transparent_hugepage/enabled
    box_fact 'box_start transparent_hugepage_defrag' cat /sys/kernel/mm/transparent_hugepage/defrag
) || :
'''


BOX_CPU_WORK_FIELDS = (
    'cpu_work_one_s', 'cpu_work_all_s', 'cpu_work_per_cpu_s', 'cpu_work_proc_mhz', 'cpu_work_aperf_mhz',
    'cpu_work_load_before', 'cpu_work_load_after',
    'cpu_logical', 'cpu_physical_cores', 'cpu_cores_per_socket', 'cpu_threads_per_core', 'cpu_sockets',
)


def box_cpuinfo(path: Path) -> dict[int, dict[str, str]]:
    """Read one record per logical CPU."""
    try:
        records: dict[int, dict[str, str]] = {}
        for block in path.read_text().split('\n\n'):
            fields = {key.strip(): value.strip() for line in block.splitlines()
                      for key, sep, value in (line.partition(':'),) if sep}
            if 'processor' in fields:
                records[int(fields['processor'])] = fields
        return records
    except (OSError, ValueError):
        return {}


def box_cpu_topology(records: dict[int, dict[str, str]]) -> dict[str, str]:
    """Count cores by socket and retain the reported cores per socket."""
    from collections import Counter

    if not records:
        return {}
    facts = {'cpu_logical': str(len(records))}
    sockets = {fields.get('physical id', '') for fields in records.values()}
    if '' not in sockets:
        facts['cpu_sockets'] = str(len(sockets))
        reported = {socket: {fields.get('cpu cores') for fields in records.values()
                             if fields.get('physical id') == socket} for socket in sockets}
        if all(len(counts) == 1 and None not in counts for counts in reported.values()):
            facts['cpu_cores_per_socket'] = ','.join(
                str(next(iter(reported[socket]))) for socket in sorted(sockets))
    cores = Counter((fields.get('physical id'), fields.get('core id')) for fields in records.values())
    if all(socket is not None and core is not None for socket, core in cores):
        facts['cpu_physical_cores'] = str(len(cores))
        facts['cpu_threads_per_core'] = ','.join(str(count) for count in sorted(set(cores.values())))
    return facts


def box_cpu_number(value: str) -> float | None:
    """Read a positive frequency."""
    from math import isfinite

    try:
        number = float(value)
    except ValueError:
        return None
    return number if isfinite(number) and number > 0 else None


def box_cpu_counters(path: Path) -> tuple[int, int] | None:
    """Read APERF and MPERF from the read-only MSR device."""
    try:
        with path.open('rb', buffering=0) as msr:
            aperf = os.pread(msr.fileno(), 8, 0xe8)
            mperf = os.pread(msr.fileno(), 8, 0xe7)
        if len(aperf) == len(mperf) == 8:
            return int.from_bytes(aperf, 'little'), int.from_bytes(mperf, 'little')
    except OSError:
        pass
    return None


def box_cpu_aperf_mhz(path: Path, before: tuple[int, int] | None, after: tuple[int, int] | None) -> float | None:
    """Scale the nominal frequency by the counter deltas."""
    if before is None or after is None:
        return None
    aperf, mperf = ((end - start) % (1 << 64) for start, end in zip(before, after, strict=True))
    if not aperf or not mperf:
        return None
    for name, units_per_mhz in (('cpufreq/base_frequency', 1000), ('acpi_cppc/nominal_freq', 1)):
        try:
            base = box_cpu_number((path / name).read_text())
        except (OSError, ValueError):
            continue
        if base is not None:
            return base / units_per_mhz * aperf / mperf
    return None


def log_box_cpu_work(root: Path, proc: str | Path = '/proc', dev_cpu: str | Path = '/dev/cpu',
                     sys_cpu: str | Path = '/sys/devices/system/cpu') -> None:
    """Time one CPU and calibrate about five seconds of equal work on all CPUs."""
    from concurrent.futures import ThreadPoolExecutor
    from hashlib import pbkdf2_hmac
    from statistics import median
    from threading import Event, Semaphore
    from time import monotonic

    def work(iterations: int) -> None:
        _ = pbkdf2_hmac('sha256', b'gate', b'cpu', iterations)

    def spread(samples: list[float | None]) -> str:
        values = [value for value in samples if value is not None]
        if not values or len(values) != len(samples):
            return 'unavailable'
        return f'min={min(values):.3f} median={median(values):.3f} max={max(values):.3f}'

    def load_average() -> str:
        try:
            values = (Path(proc) / 'loadavg').read_text().split()[:3]
            return ' '.join(values) if len(values) == 3 else 'unavailable'
        except (OSError, ValueError):
            return 'unavailable'

    def pin_cpu(cpu: int | None) -> int | None:
        if cpu is not None:
            try:
                os.sched_setaffinity(0, {cpu})
            except (AttributeError, OSError):
                return None
        return cpu

    facts: dict[str, str] = {key: 'unavailable' for key in BOX_CPU_WORK_FIELDS}
    try:
        cpus: tuple[int | None, ...] = tuple(sorted(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        cpus = ()
    if not cpus:
        cpus = (None,) * (os.process_cpu_count() or 1)
    try:
        one_iterations = 4_500_000
        started = monotonic()
        work(one_iterations)
        facts['cpu_work_one_s'] = f'{monotonic() - started:.3f}'
        calibration_iterations = max(1, one_iterations // 2)
        start_calibration = Event()

        def calibrate(cpu: int | None) -> float:
            _ = start_calibration.wait()
            _ = pin_cpu(cpu)
            begin = monotonic()
            work(calibration_iterations)
            return monotonic() - begin

        start_work = Event()
        midpoint = Semaphore(0)

        def work_after_start(cpu: int | None) -> tuple[float | None, float | None, float]:
            _ = start_work.wait()
            try:
                cpu = pin_cpu(cpu)
                msr = Path(dev_cpu) / str(cpu) / 'msr'
                before = box_cpu_counters(msr) if cpu is not None else None
                started_cpu = monotonic()
                work(half_iterations)
            finally:
                midpoint.release()
            work(half_iterations)
            ended_cpu = monotonic()
            if cpu is None:
                return None, None, ended_cpu
            after = box_cpu_counters(msr) if before is not None else None
            mhz = box_cpu_aperf_mhz(Path(sys_cpu) / f'cpu{cpu}', before, after)
            return ended_cpu - started_cpu, mhz, ended_cpu

        with ThreadPoolExecutor(max_workers=len(cpus)) as pool:
            try:
                calibration = [pool.submit(calibrate, cpu) for cpu in cpus]
            finally:
                start_calibration.set()
            slowest = max(worker.result() for worker in calibration)
            half_iterations = max(1, round(calibration_iterations * 2.5 / max(0.05, slowest)))
            try:
                workers = [pool.submit(work_after_start, cpu) for cpu in cpus]
                facts['cpu_work_load_before'] = load_average()
                started = monotonic()
            finally:
                start_work.set()
            # Sample when half the workers reach half their work.
            for _ in range((len(cpus) + 1) // 2):
                _ = midpoint.acquire()
            records = box_cpuinfo(Path(proc) / 'cpuinfo')
            facts.update(box_cpu_topology(records))
            facts['cpu_work_proc_mhz'] = spread([
                box_cpu_number(records.get(cpu, {}).get('cpu MHz', '')) if cpu is not None else None for cpu in cpus
            ])
            results = [worker.result() for worker in workers]
            facts['cpu_work_load_after'] = load_average()
        facts['cpu_work_all_s'] = f'{max(end for _, _, end in results) - started:.3f}'
        facts['cpu_work_per_cpu_s'] = spread([elapsed for elapsed, _, _ in results])
        facts['cpu_work_aperf_mhz'] = spread([mhz for _, mhz, _ in results])
    except (OSError, RuntimeError, ValueError):
        pass
    try:
        with (root / 'boot.log').open('a') as output:
            _ = output.write(''.join(f'box_start {key}={value}\n' for key, value in facts.items()))
    except OSError:
        pass


def log_box_end(root: Path, proc: str | Path = '/proc', *, fallback: bool = False) -> None:
    """Append the final CPU counters and swap total to the boot log."""
    if fallback:
        try:
            with (root / 'boot.log').open() as log:
                if any(line.startswith('box_end cpu_ticks=') for line in log):
                    return
        except OSError:
            pass
    try:
        facts = subprocess.check_output(
            ['sh', '-c', BOX_USAGE_LOG + 'box_usage end "$1"\n', 'box_usage', str(proc)],
            stderr=subprocess.DEVNULL, timeout=2, text=True)
    except (OSError, subprocess.SubprocessError):
        facts = 'box_end cpu_ticks=unavailable\nbox_end swap_total_kib=unavailable\n'
    if fallback:
        facts = facts.replace('\n', ' supervisor=unavailable\n', 1)
    try:
        with (root / 'boot.log').open('a') as output:
            _ = output.write(facts)
    except OSError:
        pass


def wait_for_metadata(root: Path) -> None:
    """Wait for the background metadata reads to release the boot log."""
    import fcntl

    with (root / 'boot.log').open('a') as metadata:
        fcntl.flock(metadata, fcntl.LOCK_SH)


def start_browser_read(root: Path) -> threading.Thread:
    """Read the files of the first Chromium start in the background.

    A new disk loads each block from its snapshot at the first read.
    Each thread is a daemon, so the guest can end during the read. An executor joins its threads at the exit.
    """
    from contextlib import suppress
    import shutil
    import signal

    part_bytes = 8 * 1024 ** 2
    sizes: list[int] = []

    def read_parts(parts: list[tuple[Path, int]]) -> None:
        with suppress(OSError):
            for path, start in parts:
                with path.open('rb', buffering=0) as source:
                    _ = source.seek(start)
                    sizes.append(len(source.read(part_bytes)))

    def read_files() -> None:
        started = time.monotonic()
        try:
            # The chromium command is a script that names the program file.
            program = re.search(r'/[^" ]*/libexec/chromium/chromium', Path(shutil.which('chromium') or '').read_text())
            if program is None:
                return
            files = [Path(program[0]).with_name(name) for name in ('chromium', 'resources.pak', 'icudtl.dat')]
            parts = [(path, start) for path in files for start in range(0, path.stat().st_size, part_bytes)]
            readers = [threading.Thread(target=read_parts, args=(parts[first::4],), daemon=True) for first in range(4)]
            for reader in readers:
                reader.start()
            for reader in readers:
                reader.join()
            with (root / 'boot.log').open('a') as log:
                _ = log.write(time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
                              + f' browser files read: {sum(sizes) // 1024 ** 2} MiB in {time.monotonic() - started:.1f} s\n')
        except (OSError, ValueError):
            pass

    # The main thread receives each signal. The readers get this mask from their parent thread.
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, signal.valid_signals())
    try:
        reader = threading.Thread(target=read_files, daemon=True)
        reader.start()
    finally:
        _ = signal.pthread_sigmask(signal.SIG_SETMASK, previous)
    return reader


# The live bootstrap verifies the tree before it calls the candidate entry point.
GUEST = (_SOURCE_COPY_SUPERVISOR + r'''import concurrent.futures, datetime, importlib, json, os, pathlib, sqlite3, subprocess, sys, time, traceback, zlib
root = pathlib.Path(os.environ.pop('GATE_BOX_DIR', '/var/lib/gate-trial'))
os.environ.pop('box_dir', None)
links = json.loads((root / 'links.json').read_text())
gate_request = json.loads((root / 'request.json').read_text()) if links.get('production') else {}
timestamps = {'nix_ready_at': time.time()}
started_at = os.environ.pop('GATE_USER_DATA_STARTED_AT', '')
if started_at:
    timestamps['user_data_started_at'] = int(started_at)
try:
    timestamps['kernel_boot_at'] = next(int(line.split()[1]) for line in pathlib.Path('/proc/stat').read_text().splitlines()
                                        if line.startswith('btime '))
except (OSError, ValueError, StopIteration):
    pass
# Read cached metadata without a network request.
for metadata_path in ('/etc/ec2-metadata/instance-identity-document', '/run/cloud-init/instance-data.json'):
    try:
        metadata = json.loads(pathlib.Path(metadata_path).read_text())
        if 'ds' in metadata:
            metadata = metadata['ds']['dynamic']['instance-identity']['document']
        timestamps['instance_running_at'] = datetime.datetime.fromisoformat(metadata['pendingTime'].replace('Z', '+00:00')).timestamp()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        continue
    break
''' + GUEST_TRANSFERS + CURRENT_FILES_GUEST_SOURCE + '\n' + _SOURCE_COPY_GUEST
         + f'from pathlib import Path\nBOX_USAGE_LOG = {BOX_USAGE_LOG!r}\n'
         + inspect.getsource(log_box_end) + '\n' + inspect.getsource(wait_for_metadata) + '\n'
         + 'import re, threading\n' + inspect.getsource(start_browser_read) + '\n'
         + r'''links['boot'] = 'warm' if (root / 'prepared').exists() else 'cold'
result = {**timestamps, 'verdict': 'ready', 'tests': 0, 'skips': 0, 'failed_modules': [], 'memory_peak_bytes': None}
if links.get('production') and links['step'] == 'size' and gate_request.get('task') != 'paired':
    result.update({key: links[key] for key in ('attempt', 'commit', 'tree')})
log = root / 'gate.log'
boot_rejection = False
timing_transfer = ExitStack()
timing_get = None
timing_path = root / '.module-seconds-prefetch'

def finish_timing_process(process):
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.kill()
        process.wait()

def prepare_result():
    # Leave the JSON object open for the final transfer times.
    body = safe_gate_record(json.dumps(result).encode()).rstrip()[:-1]
    if links.get('transfer_version') == '2':
        encoder = zlib.compressobj(1, wbits=31)
        prefix = encoder.compress(body)
        return lambda tail: prefix + encoder.compress(tail) + encoder.flush()
    return lambda tail: body + tail

try:
    if not (links.get('production') and gate_request.get('task') == 'paired'):
        result['tools'] = {}
        def tool_version(name):
            version = subprocess.run([name, '--version'], capture_output=True, text=True)
            return (version.stdout or version.stderr).strip()
        names = ('git', 'python3', 'cargo', 'rustc', 'rustdoc', 'rustup', 'cargo-nextest', 'uv', 'sqlite3')
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(names)) as tools:
            for name, version in zip(names, tools.map(tool_version, names)):
                result['tools'][name] = version
        stage('tools checked')
        if links.get('production') and gate_request.get('task') != 'cargo':
            start_browser_read(root)
        result['tools']['python_sqlite'] = sqlite3.sqlite_version
    if links['step'] == 'start':
        result['tools_ready_at'] = time.time()
        links['boot'] = 'warm' if (root / 'prepared').exists() else 'cold'
    else:
        repo = root / 'repo'
        if gate_request.get('source_form') == 'current-files':
            repo = restore_current_files(root, links, gate_request, get)
        elif links.get('production') and gate_request.get('task') == 'paired':
            subprocess.run(['git', 'clone', gate_request['clone_url'], str(repo)], check=True)
            for variant in ('base', 'changed'):
                revision = gate_request[variant]
                path = root / variant
                subprocess.run(['git', '-C', str(repo), 'worktree', 'add', '--detach', str(path), revision['commit']], check=True)
                tree = subprocess.check_output(['git', '-C', str(path), 'rev-parse', 'HEAD^{tree}'], text=True).strip()
                if tree != revision['tree']:
                    raise ValueError('The source tree differs from the request')
            repo = root / 'changed'
        else:
            if links.get('production'):
                if 'module_seconds' in links and 'GATE_SOURCE_COPY' in os.environ:
                    try:
                        timing_command = timing_transfer.enter_context(
                            transfer_command('module_seconds', get_arguments(timing_path)))
                        timing_get = subprocess.Popen(timing_command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        timing_transfer.callback(finish_timing_process, timing_get)
                    except OSError:
                        # The candidate uses its normal download if the prefetch cannot start.
                        timing_transfer.close()
                join_source_copy()
                subprocess.run(['git', '-C', str(repo), 'update-ref', 'refs/remotes/origin/main', gate_request['origin_main']], check=True)
            else:
                get('source', root / 'source.bundle')
                subprocess.run(['git', 'clone', str(root / 'source.bundle'), str(repo)], check=True)
            with timed(result, 'source_checkout'):
                subprocess.run(['git', '-C', str(repo), 'checkout', '--detach', links['commit']], check=True)
            if links.get('production'):
                with timed(result, 'source_tree_check'):
                    tree = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD^{tree}'], text=True).strip()
                    if tree != links['tree']:
                        raise ValueError('The source tree differs from the request')
                subprocess.run(['git', '-C', str(repo), 'remote', 'set-url', 'origin', links['origin']], check=True)
        stage('source ready')
        home = pathlib.Path.home() / '.claude'
        home.mkdir(exist_ok=True)
        (home / 'config').symlink_to(repo / 'config', target_is_directory=True)
        os.chdir(repo)
        from types import ModuleType
        # Load the verified startup sources for older candidate checkouts too.
        package = ModuleType('_devtools_guest_startup')
        package.__path__ = []
        sys.modules[package.__name__] = package
        for name, source in __GATE_STARTUP_SOURCES__:
            startup = ModuleType(package.__name__ + '.' + name)
            startup.__package__ = package.__name__
            startup.__file__ = str(repo / 'scripts/lib/python_startup' / (name + '.py'))
            sys.modules[startup.__name__] = startup
            exec(compile(source, startup.__file__, 'exec'), startup.__dict__)
        startup.select_checkout(sys.argv)
        candidate_path = repo / 'scripts/aws_target/gate_box.py'
        if not candidate_path.is_file():
            raise RuntimeError('candidate predates guest entry point')
        candidate = importlib.import_module('scripts.aws_target.gate_box')
        if pathlib.Path(candidate.__file__).resolve() != candidate_path.resolve():
            raise RuntimeError('The guest entry point is outside the candidate tree')
        entry = getattr(candidate, 'run_guest', None)
        if not callable(entry):
            raise RuntimeError('candidate predates guest entry point')
        if timing_get is not None and timing_get.wait() == 0:
            # Keep the candidate's existing timing read and JSON check.
            links['module_seconds'] = timing_path.as_uri()
        if gate_request.get('task') == 'cargo':
            from scripts.aws_target import cargo_box
            result.update(cargo_box.run_guest(root, gate_request, links, get))
        else:
            entry(root, links, result)
except Exception as error:
    source_copy_reply(cancel=True)
    timing_transfer.close()
    result['verdict'] = 'error'
    rejected = isinstance(error, GuestSourceRejected) or str(error) == 'candidate predates guest entry point'
    boot_rejection = rejected and 'boot_error' in links
    if rejected or isinstance(error, GuestSourceCopyFailed):
        result['error'] = str(error)
    else:
        result['error'] = safe_gate_record(traceback.format_exc().encode()).decode()
    with log.open('a') as output:
        output.write(result['error'] + '\n')
    if boot_rejection:
        record = safe_gate_record(json.dumps(result).encode())
        (root / 'boot-error.json').write_bytes(record)
        put('boot_error', record)
finally:
    paired = links.get('production') and gate_request.get('task') == 'paired'
    log_box_end(root, fallback=paired)
    timing_transfer.close()
    prepared = None
    log_times = {}
    if not paired:
        try:
            wait_for_metadata(root)
            with tempfile.TemporaryFile(dir=root) as filtered:
                with timed(result, 'log_collection'):
                    footer = b''
                    try:
                        snapshot = subprocess.run(['ps', '--ppid', '2', '-p', '2', '--deselect', '-o', 'etimes,pcpu,rss,args', '--sort=-etimes'],
                                                  capture_output=True, text=True)
                        rows = safe_gate_record(snapshot.stdout.encode()).decode().splitlines()
                        lines = [line[:200] for line in rows if 'curl' not in line][:60]
                        footer = ('\n' + '\n'.join(lines) + '\n').encode()
                    except (OSError, subprocess.SubprocessError):
                        pass
                    # Only the final PUT carries this line. The periodic uploader reads the files.
                    if links.get('production'):
                        footer += b'\nCloud gate: uploading\n'
                    footer += time.strftime('\nUTC: %Y-%m-%dT%H:%M:%SZ\n', time.gmtime()).encode()
                    collect_gate_log(filtered, footer)
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    if not boot_rejection:
                        prepared = pool.submit(prepare_result)
                    with timed(log_times, 'log_put'):
                        put('log', source=filtered)
        except Exception as error:
            result['log_error'] = str(error)
            prepared = None
    if not boot_rejection:
        stage('result upload')
        finish_result = prepared.result() if prepared is not None else prepare_result()
        log_times['result_put_started_at'] = time.time()
        payload = finish_result(b', ' + json.dumps(log_times).encode()[1:])
        name = 'result' if links['step'] == 'size' else 'ready-' + links['boot']
        transfer('PUT', name, ['--max-time', '30', '-X', 'PUT', '--data-binary', '@-', '-o', '/dev/null'],
                 content=payload)
        if links['step'] == 'start' and result['verdict'] == 'ready':
            (root / 'prepared').touch()
'''.replace('__GATE_STARTUP_SOURCES__', repr((
    ('runtime_test_proof', inspect.getsource(runtime_test_proof)),
    ('sitecustomize', inspect.getsource(python_startup)),
))))


SHELL_CURL = r'''gate_curl() {
    transfer_stage=$1
    shift
    curl_status=0
    http_code=$(curl --disable --fail --silent --write-out '%{http_code}' "$@" 2>/dev/null) || curl_status=$?
    if [ "$curl_status" -ne 0 ]; then
        case "$http_code" in
            [0-9][0-9][0-9]) ;;
            *) http_code=000 ;;
        esac
        printf '%s failed (curl exit %s, HTTP %s)\n' "$transfer_stage" "$curl_status" "$http_code" >&2
    fi
    return "$curl_status"
}
'''


# The log push keeps the first 60 process rows.
# awk reads all its input, so the record filter never writes to a closed pipe.
PROCESS_LIST_AWK = '!/curl/ && n < 60 {n++; print substr($0,1,200)}'


def log_upload(*, retry: bool = True) -> str:
    retries = shlex.join(BOX_CURL_RETRY) + ' ' if retry else ''
    return f'''(
    filtered_log=$(mktemp "$box_dir/log.XXXXXX") || exit
    trap 'rm -f "$filtered_log"' EXIT
    {{ cat "${{box_dir:-/var/lib/gate-trial}}/boot.log" "${{box_dir:-/var/lib/gate-trial}}/gate.log" "${{box_dir:-/var/lib/gate-trial}}/timeline.log" 2>/dev/null || :
        ps --ppid 2 -p 2 --deselect -o etimes,pcpu,rss,args --sort=-etimes 2>/dev/null | safe_gate_record |
            awk {shlex.quote(PROCESS_LIST_AWK)} || :
        printf '\\n'
        date --utc '+UTC: %Y-%m-%dT%H:%M:%SZ'
    }} | safe_gate_record > "$filtered_log" &&
        gate_curl 'PUT log' --config "$box_dir/log.curl" {retries}--max-time 30 -X PUT {shlex.join(BOX_LOG_UPLOAD)} -o /dev/null < "$filtered_log"
) || :'''


# The box memory use in bytes, as the guest measures it: MemTotal minus MemAvailable.
MEMORY_USED_AWK = '/^MemTotal:/ {total=$2} /^MemAvailable:/ {available=$2} END {printf "%.0f", (total-available)*1024}'
# The share of the last 10 s in which a task waited for disk; a box made from a snapshot reads each block from S3 at first use.
IO_WAIT_AWK = '/^some / {sub(/^avg10=/, "", $2); print $2; exit}'

CPU_MHZ_AWK = '''/^cpu MHz[[:space:]]*:/ {
    sub(/^[^:]*:[[:space:]]*/, "")
    if (NF != 1 || $1 !~ /^[0-9]+([.][0-9]+)?$/) next
    value = $1 + 0
    for (i = ++n; i > 1 && mhz[i-1] > value; i--) mhz[i] = mhz[i-1]
    mhz[i] = value
}
END {
    if (!n) {print "unavailable"; exit}
    median = (mhz[int((n+1)/2)] + mhz[int(n/2)+1]) / 2
    printf "min=%.3f median=%.3f", mhz[1], median
}'''


def spot_notice_read() -> str:
    metadata = 'http://169.254.169.254/latest/'
    return f'''read_spot_notice() {{
    [ ! -e "$box_dir/spot-notice" ] || return 0
    token=$(curl --disable --silent --fail --max-time 2 -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' {metadata}api/token) || return 0
    notice=$(curl --disable --silent --fail --max-time 2 -H "X-aws-ec2-metadata-token: $token" {metadata}meta-data/spot/instance-action) || return 0
    printf '%s\\n' "$notice" > "$box_dir/spot-notice"
    printf '{SPOT_NOTICE_PREFIX}%s\\n' "$notice" >> "$box_dir/timeline.log" || :
}}
'''


def log_push_loop(links: dict[str, str], interval_s: float) -> str:
    paired = bool(links.get('paired'))
    if_measuring = 'if [ -e "$box_dir/measure" ]; then continue; fi\n        ' if paired else ''
    unlock_if_measuring = 'if [ -e "$box_dir/measure" ]; then flock -u 9; continue; fi\n        ' if paired else ''
    notice = spot_notice_read() if links.get('production') else ''
    return f'''{notice}push_logs() {{
    exec 9>> "$box_dir/upload.lock"
    cpu_ticks() {{ awk '/^cpu / {{for (i=2;i<=9;i++) t+=$i; printf "%.0f %.0f\\n", t, $5+$6+$9; exit}}' /proc/stat; }}
    set -- $(cpu_ticks)
    previous_total=$1 previous_idle=$2
    while sleep {interval_s:g} && command kill -0 "$$" 2>/dev/null; do
        {if_measuring}flock -x 9 || continue
        command kill -0 "$$" 2>/dev/null || return
        {unlock_if_measuring}set -- $(cpu_ticks)
        busy=$(awk -v total="$(($1-previous_total))" -v idle="$(($2-previous_idle))" 'BEGIN {{printf "%.2f", (total>0 ? 100*(total-idle)/total : 0)}}')
        previous_total=$1 previous_idle=$2
        printf '%s loadavg=%s %s processes=%s cpu_mhz=%s io_some_avg10=%s cpu_busy_percent=%s memory_used_bytes=%s\\n' "$(date --utc '+%Y-%m-%dT%H:%M:%SZ')" "$(cat /proc/loadavg)" "$(awk '/^MemAvailable:/' /proc/meminfo)" "$(ps -e --no-headers | wc -l)" "$(awk {shlex.quote(CPU_MHZ_AWK)} /proc/cpuinfo 2>/dev/null || echo unavailable)" "$(awk {shlex.quote(IO_WAIT_AWK)} /proc/pressure/io 2>/dev/null || echo -)" "$busy" "$(awk {shlex.quote(MEMORY_USED_AWK)} /proc/meminfo)" >> "${{box_dir:-/var/lib/gate-trial}}/timeline.log" || :
        {'read_spot_notice' + chr(10) + '        ' if notice else ''}{log_upload()}
        flock -u 9
    done
}}
push_logs &
log_push_pid=$!
'''


BWRAP_UNAVAILABLE_STAGE = 'bwrap unavailable: bwrap or unprivileged user namespaces do not work for gate-trial'


def boot_trap(cold: str, warm: str, *, production: bool, private_tools: bool = False) -> str:
    """Publish a shell failure before the tool shell can publish a result."""
    destination = f'destination="$box_dir/{cold}.curl"'
    if cold != warm:
        destination += f'\n        if [ -e "$box_dir/prepared" ]; then destination="$box_dir/{warm}.curl"; fi'
    poweroff = '    shutdown -h now || :\n' if production else ''
    tool_failure = 'GateToolsUnavailable' if private_tools else 'Tool preparation failed'
    return BOX_USAGE_LOG + fr'''boot_failed() {{
    status=$?
    set +e
    trap - EXIT
    if ! grep -q '^box_end cpu_ticks=' "$box_dir/boot.log"; then
        box_usage end /proc | sed '1s/$/ supervisor=unavailable/' >> "$box_dir/boot.log"
    fi
    if [ -n "${{log_push_pid:-}}" ]; then
        kill "$log_push_pid" 2>/dev/null || :
        wait "$log_push_pid" 2>/dev/null || :
    fi
    if [ -f "$box_dir/upload.lock" ]; then
        # An upload that runs lives on after its loop; it must end before the final log PUT.
        flock -x "$box_dir/upload.lock" true 2>/dev/null || :
    fi
    if [ "$status" -ne 0 ]; then
        flock -s "$box_dir/boot.log" true || :
        if ! grep -q '^box_start ami_hash=' "$box_dir/boot.log"; then
            for field in instance_life_cycle instance_type availability_zone_id ami_hash; do
                printf 'box_start %s=unavailable\n' "$field" >> "$box_dir/boot.log"
            done
        fi
        {log_upload(retry=False)}
        {destination}
        stage=$(sed -n 's/^[0-9T:Z-]\{{20\}} stage=//p' "$box_dir/boot.log" | tail -n 1)
        if [ "$stage" = 'tool preparation' ]; then
            message='{tool_failure}'
        elif [ "$stage" = '{BWRAP_UNAVAILABLE_STAGE}' ]; then
            message="stage=$stage"
        else
            message="The box failed at stage ${{stage:-boot}}"
        fi
        message=$(printf '%s' "$message" | LC_ALL=C tr -d '[:cntrl:]' | sed 's/[\\"]/\\&/g')
        file="${{box_dir:-/var/lib/gate-trial}}/boot-error.json"
        if {{ [ -f "$file" ] && [ -s "$file" ]; }} ||
            printf '{{"verdict":"error","error":"%s (exit %s)"}}' "$message" "$status" > "$file"; then
            safe_gate_record < "$file" |
                gate_curl 'PUT boot error' --config "$destination" {shlex.join(BOX_CURL_RETRY)} --max-time 30 -X PUT --data-binary @- -o /dev/null || :
        fi
    fi
{poweroff}    exit "$status"
}}
trap boot_failed EXIT
'''


GATE_IMAGE_OWNER_TAG = 'cloud-claude-gate-image'


STYLE_INSTALL = r"""
printf '%s  %s\n' "$2" "$1" | sha256sum -c - || { echo "cargo-style sha256 failed" >&2; exit 21; }
rm -rf -- "$3" && mkdir "$3" && tar -xzf "$1" -C "$3" || exit 22
nix-store --import < "$3/closure" >/dev/null || exit 23
rm "$3/closure" "$1"
"""


def user_data(links: dict[str, str], revision: str, lifetime_minutes: int, log_push_s: float,
              module_time_limit_s: float, *, tool_paths: tuple[str, ...] = ()) -> str:
    """Run directly in amazon-init on each boot."""
    from scripts.lib import conf
    image_tools = links.get('image_tools') == 'true'
    shell = "nix --extra-experimental-features 'nix-command flakes' shell \"$@\" --command bash"
    if image_tools:
        prepare_tools = 'export PATH="/etc/gate-tools/profile/bin:$PATH"\n'
        shell = 'bash'
    elif tool_paths:
        from scripts.aws_target.gate_source import NIX_BINARY_CACHE
        prepare_tools = f'''set -- {shlex.join(tool_paths)}
if ! nix --extra-experimental-features nix-command path-info --recursive "$@" >/dev/null 2>&1; then
    nix --extra-experimental-features nix-command copy --from {NIX_BINARY_CACHE} "$@"
fi
'''
    else:
        packages = conf.read_or_repository('cloud_gate').words('packages')
        prepare_tools = 'set -- ' + shlex.join(f'github:NixOS/nixpkgs/{revision}#{name}' for name in packages) + '\n'
    if links['step'] == 'size':
        cold = warm = 'boot_error' if 'boot_error' in links else 'result'
    else:
        cold, warm = 'ready-cold', 'ready-warm'
    shell_links = {'log', 'guest', 'request', *style_tools.NAMES, cold, warm}
    signed = set(signed_urls(links))
    link_rows = '\n'.join(
        f'{json.dumps(key)}\t{int(key in shell_links)}\t{int(value in signed)}\t{json.dumps(value)}'
        for key, value in {**links, 'module_time_limit_s': module_time_limit_s}.items())
    def download(key: str, name: str) -> str:
        return (f"gate_curl 'GET {key}' --config \"$box_dir/{key}.curl\" {shlex.join(BOX_CURL_RETRY)} "
                f'--max-time 60 -o "$box_dir/{name}"\n')
    starts = ends = ''
    for name in style_tools.NAMES:
        if name not in links:
            continue
        archive = name + '.tar.gz'
        digest = shlex.quote(links[name + '_sha256'])
        starts += f'''(
{download(name, archive).rstrip()} || exit 20
bash -ec {shlex.quote(STYLE_INSTALL)} install "$box_dir/{archive}" {digest} "$box_dir/{name}"
) &
{name}_pid=$!
'''
        ends += f'''wait "${name}_pid" || {{
    case $? in
        20) cause=download ;;
        21) cause=sha256 ;;
        22) cause=unpack ;;
        23) cause=import ;;
        *) cause=setup ;;
    esac
    echo "$(date --utc +%FT%TZ) stage=cargo-style $cause failed"
    exit 1
}}
'''
    downloads = download('guest', 'guest.py')
    if 'request' in links:
        downloads = (downloads.rstrip() + ' &\nguest_pid=$!\nrequest_status=0\n'
                     + download('request', 'request.json').rstrip() + ' || request_status=$?\n'
                     + 'wait "$guest_pid" || exit $?\n'
                     + '[ "$request_status" -eq 0 ] || exit "$request_status"\n')
    production = bool(links.get('production'))
    overlap_source = (production and links['step'] == 'size' and 'request' in links
                      and 'source_sha256' not in links and 'paired' not in links)
    controller = ''
    if production:
        try:
            source_digest = sha256(Path(__file__).read_bytes()).hexdigest()
        except OSError:
            pass
        else:
            controller = f'{source_digest} {sha256(GUEST.encode()).hexdigest()}'
    # The boot script's 077 protects its files; tests expect the normal umask.
    cpu_work = ('import os\nfrom pathlib import Path\n' + f'BOX_CPU_WORK_FIELDS = {BOX_CPU_WORK_FIELDS!r}\n'
                + '\n'.join(inspect.getsource(function) for function in (
                    box_cpuinfo, box_cpu_topology, box_cpu_number, box_cpu_counters, box_cpu_aperf_mhz, log_box_cpu_work))
                + "\nlog_box_cpu_work(Path(os.environ['box_dir']))\n")
    cpu_work_unavailable = shlex.join(f'box_start {key}=unavailable' for key in BOX_CPU_WORK_FIELDS)
    session = '''set +x +v
umask 022
''' + SHELL_CURL + starts + '''printf '%s stage=tools ready\\n' "$(date --utc '+%Y-%m-%dT%H:%M:%SZ')"
''' + f'''flock -x "$box_dir/upload.lock" python3 -I -c {shlex.quote(cpu_work)} ||
    printf '%s\\n' {cpu_work_unavailable} >> "$box_dir/boot.log" || :
''' + box_metadata_log() + downloads + ends
    profile_tools = '''cp -af /etc/gate-tools/profile/bin/. "$box_dir/tool-profile/"
tool_folders=
tool_outputs=$(readlink -f /etc/gate-tools/profile) || tool_outputs=
''' if image_tools else '''# Link each pinned tool into the profile, so tools and sys.executable have the natedev paths.
tool_folders=
old_ifs=$IFS
IFS=:
for tool_folder in $PATH; do
    case "$tool_folder" in /nix/store/*) tool_folders="$tool_folder $tool_folders" ;; esac
done
IFS=$old_ifs
for tool_folder in $tool_folders; do
    for tool in "$tool_folder"/*; do
        if [ -x "$tool" ] && [ ! -d "$tool" ]; then ln -sf "$tool" "$box_dir/tool-profile/"; fi
    done
done
'''
    fonts = '''cp /etc/gate-tools/profile/fonts.conf "$box_dir/fonts.conf"
''' if image_tools else '''tool_outputs=$(nix --extra-experimental-features "nix-command flakes" path-info "$@") || tool_outputs=
{
    printf '<?xml version="1.0"?>\\n<!DOCTYPE fontconfig SYSTEM "fonts.dtd">\\n<fontconfig>\\n'
    printf '  <include ignore_missing="yes">/etc/fonts/fonts.conf</include>\\n'
    for tool_output in $tool_outputs; do
        if [ -d "$tool_output/share/fonts" ]; then printf '  <dir>%s/share/fonts</dir>\\n' "$tool_output"; fi
    done
    printf '</fontconfig>\\n'
} > "$box_dir/fonts.conf"
'''
    cargo_id = 'ln -sf "$(command -v id)" /usr/bin/id\n' if 'cargo_source' in links else ''
    profile = f'''{cargo_id}ln -sf "$(command -v bash)" /bin/bash
ln -sf "$(command -v zsh)" /bin/zsh
mkdir -p "$box_dir/tool-profile"
cp -a /run/current-system/sw/bin/. "$box_dir/tool-profile/"
{profile_tools}ln -sf "$(command -v python3)" "$box_dir/tool-profile/python3"
ln -sf "$(command -v chromium)" "$box_dir/tool-profile/google-chrome"
mount --bind "$box_dir/tool-profile" /run/current-system/sw/bin
chown -R gate-trial:users "$box_dir"
# The test fixtures expect the natedev folder layout: /build and /session exist.
install -d -m 1775 -o root -g users /build
install -d -m 755 -o gate-trial -g users /session
{fonts}unset GATE_NIX_TOOL_PROFILE
export GATE_CONTROLLER_INPUTS={shlex.quote(controller)}
if [ -n "$tool_outputs" ] && system_profile=$(readlink -f /run/current-system); then
    export GATE_NIX_TOOL_PROFILE="$system_profile $tool_folders $tool_outputs"
fi
runuser -u gate-trial -- env HOME=/home/gate-trial XDG_RUNTIME_DIR=/run/user/$(id -u gate-trial) DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$(id -u gate-trial)/bus bash -c '
tool_path=$PATH
unset __NIXOS_SET_ENVIRONMENT_DONE __ETC_PROFILE_SOURCED
. /etc/profile
export PATH="/run/current-system/sw/bin:$tool_path:$PATH"
export FONTCONFIG_FILE="$box_dir/fonts.conf"
if ! bwrap --ro-bind / / true; then
    printf "%s stage={BWRAP_UNAVAILABLE_STAGE}\\n" "$(date --utc +%FT%TZ)" >&2
    exit 1
fi
printf "%s stage=bwrap ready\\n" "$(date --utc +%FT%TZ)" >&2
exec python3 "$box_dir/guest.py"'
'''
    deadline = (f'systemd-run --unit=cloud-gate-expiry --on-calendar=@{int(links["expires"])} /run/current-system/sw/bin/shutdown -h now'
                if production else f'shutdown -h +{lifetime_minutes}')
    boot = f'''#!/bin/sh
set +x +v
GATE_USER_DATA_STARTED_AT=$(date --utc +%s)
export GATE_USER_DATA_STARTED_AT
{deadline}
set -eu
umask 077
box_dir=${{GATE_BOX_DIR:-/var/lib/gate-trial}}
export box_dir GATE_BOX_DIR="$box_dir"
mkdir -p "$box_dir"
if [ -f "$box_dir/boot-error.json" ]; then rm -f "$box_dir/boot-error.json"; fi
: > "$box_dir/boot.log"
exec >> "$box_dir/boot.log" 2>&1
export PATH=$PATH:/run/current-system/sw/bin
printf '{{' > "$box_dir/links.json"
: > "$box_dir/transfer-secrets"
tab=$(printf '\\t')
separator=
while IFS="$tab" read -r key shell_config signed_link value; do
    printf '%s\\n  %s: %s' "$separator" "$key" "$value" >> "$box_dir/links.json"
    separator=,
    if [ "$shell_config" -eq 1 ]; then
        name=${{key#\\"}}
        name=${{name%\\"}}
        printf 'url = %s\\n' "$value" > "$box_dir/$name.curl"
    fi
    if [ "$signed_link" -eq 1 ]; then
        url=${{value#\\"}}
        url=${{url%\\"}}
        printf '%s\\n' "$url" >> "$box_dir/transfer-secrets"
    fi
done <<'GATE_LINKS'
{link_rows}
GATE_LINKS
printf '\\n}}\\n' >> "$box_dir/links.json"
safe_gate_record() {{
    perl -e {shlex.quote(GATE_RECORD_FILTER)} "$box_dir/transfer-secrets" -
}}
{SHELL_CURL}{boot_trap(cold, warm, production=production, private_tools=bool(tool_paths))}printf '%s stage=boot\\n' "$(date --utc '+%Y-%m-%dT%H:%M:%SZ')"
{box_start_log()}{log_upload()}
{log_push_loop(links, log_push_s)}touch "$box_dir/timeline.log"
id -u gate-trial >/dev/null 2>&1 || useradd -m -g users gate-trial
loginctl enable-linger gate-trial
export PYTHONUNBUFFERED=1
printf '%s stage=tool preparation\\n' "$(date --utc '+%Y-%m-%dT%H:%M:%SZ')"
{prepare_tools}{shell} -ec '''
    suffix = ' gate-tools "$@"\n'
    serial = boot + shlex.quote(session + profile) + suffix
    if not overlap_source:
        return _pack_boot(serial)

    # Check all guest code before the copy can run during root setup.
    guest_program = GUEST.encode()
    launch = f'''import hashlib, os, sys
with open(os.environ['box_dir'] + '/guest.py', 'rb') as guest:
    bootstrap = guest.read({len(guest_program) + 1})
if hashlib.sha256(bootstrap).hexdigest() == {sha256(guest_program).hexdigest()!r}:
    exec(bootstrap[:{len(_SOURCE_COPY_SUPERVISOR.encode())}])
    sys.exit(boot_with_source(bootstrap, image_tools={image_tools!r}))
os.execvp(sys.argv[1], sys.argv[1:])
'''
    # Set the owner before the copy starts. Do not change owners in the active checkout.
    owner = 'chown -R gate-trial:users "$box_dir"'
    private_profile = profile.replace(owner, 'chown -R gate-trial:users "$box_dir/tool-profile"')
    parallel_session = session + f'''{owner}
gate_profile() {{
export -nf gate_profile
{private_profile}}}
export -f gate_profile
exec python3 -I -c {shlex.quote(launch)} bash -ec 'gate_profile "$@"' gate-profile "$@"
'''
    return _pack_boot(boot + shlex.quote(parallel_session) + suffix)


def _pack_boot(boot: str) -> str:
    raw = boot.encode()
    if len(raw) <= 16384:
        return boot
    # Repeated package references and signing fields compress to fit EC2 user data.
    packed = b64encode(compress(raw, mtime=0)).decode()
    script = f'''#!/bin/sh
set +x +v
export PATH=$PATH:/run/current-system/sw/bin
exec bash -o pipefail -c 'base64 -d | gzip -dc | sh' <<'GATE_BOOT'
{packed}
GATE_BOOT
'''
    if len(script.encode()) > 16384:
        raise ValueError('The gate boot script exceeds the EC2 user data limit')
    return script



def encode_run(run: object) -> dict[str, object]:
    """Return the complete gate result for object transfer."""
    from scripts.test_times import gate_record
    from dataclasses import asdict
    from typing import cast
    if not isinstance(run, GateRun):
        raise TypeError('expected a completed gate')

    def encode_job(job: GateJobResult) -> dict[str, object]:
        row: dict[str, object] = asdict(job)
        row['kind'] = job.kind.name
        del row['wall_clock']
        if isinstance(job.wall_clock, gate_record.WallClockSpan):
            row['started_at'] = job.wall_clock.started_at
            row['ended_at'] = job.wall_clock.ended_at
        times = row['times']
        if isinstance(times, dict) and 'tests_run' in times:
            # The record carries the test times and read lists; natedev reads only the counts here.
            row['times'] = {key: value for key, value in cast(dict[str, object], times).items()
                            if key not in ('config_reads', 'folder_scans', 'content_reads', 'used_reads')} | {'tests': []}
        return row

    jobs = [encode_job(job) for job in run.jobs]
    # A missing executions list means the executions are the jobs: no module ran twice.
    executions = {} if run.executions == run.jobs else {'executions': [encode_job(job) for job in run.executions]}
    return {'jobs': jobs, **executions,
            'seconds': run.seconds, 'peak_memory_mib': run.peak_memory_mib,
            'tests_reused': run.tests_reused, 'selection_certified': run.selection_certified,
            'time_limit_report': run.time_limit_report}


def decode_run(value: object) -> GateRun:
    """Validate the transferred result before computing its verdict."""
    from scripts.test_times import gate_record
    from scripts.aws_target.ledger import mapping, rows, text
    import math
    from typing import cast

    def number(row: dict[str, object], key: str) -> float:
        value = row[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f'{key}: expected a finite nonnegative number')
        try:
            result = float(value)
        except OverflowError as error:
            raise ValueError(f'{key}: expected a finite nonnegative number') from error
        if not math.isfinite(result) or result < 0:
            raise ValueError(f'{key}: expected a finite nonnegative number')
        return result

    def job(row: dict[str, object]) -> GateJobResult:
        status = row['returncode']
        if type(status) is not int:
            raise ValueError('expected an integer status')
        times = mapping(row['times'])
        measured = (cast(gate_record.ModuleTimes, cast(object, times)) if 'tests_run' in times
                    else gate_record.NoModuleTimes(str(times.get('reason', 'timing does not apply'))))
        restart = row['restart']
        if restart not in ('', 'hold'):
            raise ValueError('unknown restart')
        wall_clock_fields = {key: number(row, key) for key in ('started_at', 'ended_at') if key in row}
        if len(wall_clock_fields) == 2:
            wall_clock: gate_record.WallClockSpan | gate_record.WallClockNotRecorded = gate_record.WallClockSpan(
                wall_clock_fields['started_at'], wall_clock_fields['ended_at'])
        elif wall_clock_fields:
            wall_clock = gate_record.WallClockNotRecorded('box result has only one module time')
        else:
            wall_clock = gate_record.WallClockNotRecorded('box result has no module times')
        return GateJobResult(text(row, 'suite'), text(row, 'module'), status, number(row, 'seconds'),
                             str(row['output']), str(row['killed_for']), row['tripwire_tripped'] is True,
                             GateJobKind[text(row, 'kind')], number(row, 'cpu_seconds'), measured,
                             number(row, 'peak_mib'), restart, wall_clock=wall_clock)

    row = mapping(value)
    # A newer box leaves out the executions list when it equals the jobs list.
    for key in ('tests_reused', 'selection_certified'):
        if type(row[key]) is not bool:
            raise ValueError(f'{key}: expected a boolean')
    return GateRun(tuple(job(item) for item in rows(row, 'jobs')), number(row, 'seconds'),
                   number(row, 'peak_memory_mib'), row['tests_reused'] is True,
                   row['selection_certified'] is True, tuple(job(item) for item in rows(row, 'executions' if 'executions' in row else 'jobs')),
                   str(row.get('time_limit_report', '')))


def execution_records(value: GateRun) -> list[gate_record.Execution]:
    """Keep every attempt's output for the gate record writer."""
    from scripts.test_times import gate_record
    return [gate_record.Execution(job.suite, job.module, job.seconds, job.cpu_seconds, job.peak_mib,
                                  job.returncode, job.restart, job.times, job.output,
                                  wall_clock=job.wall_clock)
            for job in value.executions or value.jobs]


def completion_selection(mode: str, *, split: bool) -> Literal["full", "affected", "subset"]:
    """Classify a record from the assignment."""
    if split:
        return "subset"
    return "affected" if mode == SuiteMode.TARGETED.value else "full"


def completion_record(value: object, attempt: str, commit: str, tree: str, host: str,
                      started: float, ended: float, mode: str, *, split: bool = False) -> dict[str, object]:
    """Return an explicit buildlog record with the remote host identity."""
    from scripts.test_times import gate_record
    from datetime import UTC
    from scripts.buildlog import record, store
    import os
    if not isinstance(value, GateRun):
        raise TypeError('expected a completed gate')
    modules = gate_record.module_runs(execution_records(value), gate_record.slow_test_s())
    suites = [{'suite': suite, 'wall_s': max((job.seconds for job in value.jobs if job.suite == suite), default=0),
               'status': int(any(job.returncode for job in value.jobs if job.suite == suite))}
              for suite in sorted({job.suite for job in value.jobs})]
    return {'kind': 'gate_run', 'v': record.RECORD_VERSION, 'id': 'gate-' + attempt, 'host': host,
            'started_at': datetime.fromtimestamp(started, UTC).isoformat(),
            'ended_at': datetime.fromtimestamp(ended, UTC).isoformat(), 'wall_s': value.seconds,
            'hold_wait_s': 0, 'selection': completion_selection(mode, split=split),
            'reason': 'time limit' if value.time_limit_report else 'cloud gate',
            'vcpus': os.cpu_count() or 1, 'status': int(not value.passed),
            'max_jobs': getattr(value, 'max_jobs', os.cpu_count() or 1),
            'peak_mib': value.peak_memory_mib, 'cap_mib': 0, 'checkout': '/var/lib/gate-trial/repo',
            'branch': 'HEAD', 'sha': commit, 'tree': tree, 'source': store.CLOUD_GATE_SOURCE, 'step': mode,
            'aborted': False, 'dirty': False, 'dirty_paths': [], 'dirty_path_count': 0,
            'suites': suites, 'modules': modules, 'slow_test_s': gate_record.slow_test_s(),
            'tests_run': sum(module['tests_run'] for module in modules)}

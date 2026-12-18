"""Route a gate to AWS from the gate process and keep each attempt folder. The worker runs in cloud_gate."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import ast
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
from threading import Lock
import time
from typing import BinaryIO, Literal, TextIO, cast, get_args, override
from uuid import uuid4

from scripts.aws_target import gate_box, gate_dispatch, gate_source, key_refusal, ledger
from scripts.aws_target.aws_cli import AwsUnavailable
from scripts.aws_target.controller_lock import control_lock
from scripts.aws_target.config import (AwsOn, CloudGateSwitch, account_settings_path, cloud_gate_launch_switch,
    cloud_gate_off_reason, gate_deployment, gate_regions)
from scripts.aws_target.daily_limit import (COUNTED_IN_DAILY_LIMIT, OUTSIDE_DAILY_LIMIT, DailyLimitScope,
    OutsideDailyLimit)
from scripts.aws_target.gate_pin import BOX_TYPE_PIN, REGION_PIN
from scripts.build_queue import (admission_client, admission_protocol as wire, execution_identity, placement,
    progress_profile, queue_place, snapshot_codec)
from scripts.build_queue.admission_wire import CloudGroup, NoCloudGroup, NO_CLOUD_GROUP
from scripts.copies import caller_env
from scripts.lib import cancellation, file_lock, git_index, process_stop, waits
from scripts.lib.build_steps import GATE_MACHINE_FAILURE_STATUS
from scripts.build_targets import target_config
from scripts.buildlog import store
from scripts.lib import conf
from scripts.build_queue.admission_jobs import GATE_JOB_NOT_RECORDED, GateJobNotRecorded, StepJob
from scripts.lib.process_start import process_start, Started, Unreadable
from scripts.lib.file_lock import LockResult, exclusive
from scripts.build_queue import admission_records
from scripts.production import affected_modules
from scripts.production.gate_modules import GateRefused, is_test_module
from scripts.production.gate_routes import GatePlacementIncomplete
from scripts.production import gate
from scripts.style.git_process import parse_tree_listing
from scripts.test_times import gate_record
from scripts.aws_target import cloud_gate, gate_availability
# The admission service reads availability and reconcile_dispatch from this module.
from scripts.aws_target.gate_availability import availability as availability


@dataclass(frozen=True)
class CloudMachineFailure(cloud_gate.CloudDeclined):
    """A known AWS fault prevented a test verdict."""


class AwsGateUnavailable(GatePlacementIncomplete):
    """AWS could not complete the run within its retry limits."""

    @property
    @override
    def status(self) -> int:
        return GATE_MACHINE_FAILURE_STATUS


class GateRequestRefused(GateRefused):
    """The request or the tested tree is at fault, so the run ends."""


@dataclass(frozen=True)
class CloudRunIncomplete:
    reason: str = 'The AWS gate ended without a verdict'


@dataclass(frozen=True)
class CloudCompleted:
    run: gate.GateRun


@dataclass(frozen=True)
class CloudPartCompleted(CloudCompleted):
    folder: Path
    record: dict[str, object]


@dataclass
class AssignedCloudGate:
    """The queue has granted this gate a cloud slot."""
    binding: gate_dispatch.GateDispatchBinding
    holder: placement.ClaimHolderIdentity
    outcome: CloudRunIncomplete | cloud_gate.CloudDeclined | CloudCompleted = CloudRunIncomplete()
    item: admission_records.ItemRecord = admission_records.MISSING_ITEM
    # The aws-gate-request file this dispatch claimed; None until claim_aws_gate_request saves it.
    request: Path | None = None

    @property
    def journal(self) -> gate_dispatch.GateDispatchJournal:
        return gate_dispatch.GateDispatchJournal(self.binding.journal)

    def bind_request(self, request: dict[str, object]) -> None:
        """Add the coordinator's claim and List item to the guest request."""
        request['placement_claim'] = self.binding.claim.claim_id
        request['item'] = self.item.payload()


@dataclass
class CloudAttempt:
    directory: Path
    mode: gate.SuiteMode
    identifier: str = ''
    interruptions: int = 0
    gate_job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED
    dispatch: AssignedCloudGate | cloud_gate.UnassignedCloudGate = cloud_gate.UNASSIGNED_CLOUD_GATE
    daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT
    lost_verdict: bool = False
    outcome_path: Path | None = None


def retryable_cloud_failure(outcome: dict[str, object]) -> cloud_gate.RetryableCloudFailure:
    status = outcome.get('status')
    if status == cloud_gate.RetryableCloudFailure.SPOT and outcome.get('interruption_code') in cloud_gate.SPOT_INTERRUPTION_CODES:
        return cloud_gate.RetryableCloudFailure.SPOT
    if status == cloud_gate.RetryableCloudFailure.BOX or status == cloud_gate.RetryableCloudFailure.LOST:
        return cloud_gate.RetryableCloudFailure(status)
    return cloud_gate.RetryableCloudFailure.NONE


def _claim_bookings(episode: str, attempt: int) -> tuple[Path, tuple[ledger.GateReservation, ...]]:
    claim_id = execution_identity.assigned_claim_id(episode, f'{attempt:032x}')
    directory = target_config.ssh_target_state_directory('aws')
    return directory, ledger.CostLedger(directory).gate_claim_reservations(claim_id)


def settlement(episode: str, attempt: int) -> placement.Settled | placement.Pending:
    """Read settlement for the exact claim from the ledger."""
    try:
        _, rows = _claim_bookings(episode, attempt)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        return placement.Pending('The AWS gate ledger is unavailable')
    if any(ledger.gate_is_open(row) for row in rows):
        return placement.Pending('AWS launch settlement remains pending')
    return placement.Settled()


@dataclass
class CloudReservation:
    sidecar: Path
    status: int = 1


@contextmanager
def cloud_reservation(repo: Path, sidecar: Path, work: gate.SuiteMode | StepJob, *,
                      gate_job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED,
                      group: CloudGroup | NoCloudGroup = NO_CLOUD_GROUP) -> Generator[CloudReservation]:
    """Keep the route's cloud slot until its result or fallback returns."""
    pid = os.getpid()
    start = admission_records.process_start_time(pid)
    if start is None:
        raise GateRefused('The cloud route has no live process identity')
    owner, episode, since = wire.Owner(pid, start), uuid4().hex, time.time()
    step = work.step if isinstance(work, StepJob) else work.value
    job = work if isinstance(work, StepJob) else gate_job
    profile = admission_records.ProgramProfile(step, str(Path(__file__).resolve().parents[2]), str(repo.resolve()),
        admission_records.HistoryPeakSizing(0, admission_records.FirstProgramPeak(0), 0.0))
    def refresh() -> wire.AdmitRequest:
        request = admission_client.step_request([step], str(repo), owner, since, str(sidecar), episode,
            profile)
        run = request.run if isinstance(request.plan, admission_records.StepPlan) else wire.RunIdentity(pid, start)
        return replace(request, place=wire.CloudPlace('aws', group), identity=replace(request.identity, job=job), run=run)
    with ExitStack() as held_slot:
        try:
            held = held_slot.enter_context(queue_place.held_reservation(queue_place.RefreshedRequest(refresh),
                                                                        resume_key=str(Path(sidecar).resolve())))
        except queue_place.QueuePlaceRefused as error:
            raise GateRefused(str(error)) from error
        reservation = CloudReservation(sidecar)
        try:
            yield reservation
        finally:
            held.status = reservation.status


def outcome_result(folder: Path, outcome: dict[str, object]) -> dict[str, object]:
    """Read a complete outcome's result: its named file, or the result an older outcome holds."""
    return gate_availability.read(folder / cloud_gate.RESULT_FILE) if outcome.get('result_file') == cloud_gate.RESULT_FILE else ledger.mapping(outcome['result'])


def retry_missing_verdict(folder: Path, book: ledger.CostLedger, reason: str) -> cloud_gate.CloudDeclined:
    """Record a lost verdict when the launch ID or the settled token identifies a box."""
    path = folder / 'launch.json'
    launch = gate_availability.read(path) if path.exists() else {}
    arguments = ledger.mapping(launch.get('arguments', {}))
    if launch.get('instance') or (arguments.get('ClientToken') and booking_terminated(folder, book)):
        cloud_gate.save(folder / 'outcome.json', {'status': cloud_gate.RetryableCloudFailure.LOST.value, 'reason': reason})
        return CloudMachineFailure(reason)
    return cloud_gate.CloudDeclined(reason)


def _outcome_imported(folder: Path) -> bool:
    # The attempt fixes the record ID. The import can remove the result file.
    try:
        return gate_availability.read(folder / 'imported.json').get('id') == 'gate-' + folder.name
    except (FileNotFoundError, ValueError):
        return False


def _import_already_appended(marker: Path, handle: BinaryIO, destination: Path, record_id: str) -> bool:
    """Search the bytes that another import could have appended for this record."""
    try:
        saved = gate_availability.read(marker)
    except FileNotFoundError:
        return False
    if saved.get('id') != record_id or saved.get('destination') != str(destination):
        return False
    offset = saved.get('offset')
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise ValueError('The gate import marker has an invalid file offset')
    _ = handle.seek(offset)
    with open(handle.fileno(), 'rb', closefd=False) as tail:
        for line in tail:
            try:
                previous = cast(object, json.loads(line))
            except ValueError:
                continue
            if isinstance(previous, dict) and cast(dict[str, object], previous).get('id') == record_id:
                return True
    return False


def import_record(folder: Path, row: dict[str, object]) -> None:
    record = ledger.mapping(row['record'])
    host = ledger.text(record, 'host')
    if not host or Path(host).name != host or host in ('.', '..'):
        raise ValueError('Invalid remote host')
    at = datetime.fromisoformat(ledger.text(record, 'started_at')).timestamp()
    record_id = ledger.text(record, 'id')
    # The record keeps the box host; the file is the one AWS place.
    destination = store.host_file(store.CLOUD_GATE_PLACE, at).absolute()
    marker = folder / 'import-boundary.json'
    with store.locked_append(destination) as handle:
        # The lock repairs a partial row before it gives us the offset.
        offset = handle.tell()
        if not _import_already_appended(marker, handle, destination, record_id):
            cloud_gate.save(marker, {'id': record_id, 'destination': str(destination), 'offset': offset})
            run = gate_box.decode_run(row['gate'])
            gate_record.keep_failure_logs(record_id, store.CLOUD_GATE_PLACE, at,
                cast(list[gate_record.ModuleRun], record['modules']), gate_box.execution_records(run))
            store.append_locked(handle, gate_record.row_with_kept_read_sets(record, destination.parent))
    from scripts.buildlog.record import keep_result
    imported: dict[str, object] = {'id': record_id}
    try:
        # The result leaves the checkout: a gate copy is a reused slot.
        imported['result'] = keep_result(json.dumps(row).encode(), store.CLOUD_GATE_PLACE, at, record_id)
    except OSError as error:
        gate_record.report_not_written(error)
    cloud_gate.save(folder / 'imported.json', imported)
    if 'result' in imported:
        try:
            (folder / cloud_gate.RESULT_FILE).unlink(missing_ok=True)
        except OSError as error:
            gate_record.report_not_written(error)


@dataclass(frozen=True)
class MissingGateIndex:
    """The checkout has no index file."""


@dataclass(frozen=True)
class GateIndexStamp:
    device: int
    inode: int
    changed_ns: int
    modified_ns: int

    @classmethod
    def read(cls, path: Path) -> GateIndexStamp | MissingGateIndex:
        try:
            info = path.stat()
        except FileNotFoundError:
            return MissingGateIndex()
        return cls(info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns)


@contextmanager
def stable_gate_index(source: Path) -> Generator[Path]:
    def contents(path: Path) -> bytes:
        with suppress(FileNotFoundError):
            return path.read_bytes()
        return b''

    with tempfile.TemporaryDirectory(prefix='cloud-gate-index-') as temporary:
        index = Path(temporary) / 'index'
        stamp = GateIndexStamp.read(source)
        # Keep the stat cache and its timestamp for Git's racy-entry check.
        with suppress(FileNotFoundError):
            git_index.private_copy(source, index)
        copied = contents(index)
        yield index
        if contents(source) != copied or GateIndexStamp.read(source) != stamp:
            raise GateRefused('The Git index changed during the checkout read')


def working_tree(repo: Path) -> tuple[str, set[str]]:
    head, index_path = gate.checked_git(
        repo, 'rev-parse', '--path-format=absolute', 'HEAD^{tree}', '--git-path', 'index').split('\n', 1)
    routed = gate.routed_gate_tree(repo)
    bound = routed.tree if isinstance(routed, gate.RoutedGateTree) else head

    def git(index: Path, *arguments: str, input: bytes = b'') -> bytes:
        environment = {**os.environ, 'GIT_INDEX_FILE': str(index)}
        return subprocess.run(['git', *arguments], cwd=repo, env=environment, input=input,
                              check=True, capture_output=True).stdout

    with stable_gate_index(Path(index_path)) as index:
        index_changes = git(index, 'diff-index', '--cached', '--no-renames', '--ignore-submodules=none',
                            '--name-status', '-z', head)
        files = git(index, 'ls-files', '-v', '-z', '--cached', '--modified', '--others', '--exclude-standard')
        states = {entry[:1] for entry in files.split(b'\0') if entry}
        # H marks tracked entries. Other tags can indicate changes or skipped checks.
        if bound == head and not index_changes and states <= {b'H'}:
            return head, set()
        staged = index_changes.split(b'\0')
        skipped = any(state == b'S' or state.islower() for state in states)
        if bound != head or b'D' in staged[::2] or skipped:
            # Keep removed paths and read files that the copied index marks to skip.
            entries = git(index, 'ls-files', '--stage', '-z')
            index = index.with_name('working')
            _ = git(index, 'read-tree', bound, head)
            _ = git(index, 'update-index', '--replace', '-z', '--index-info', input=entries)
        _ = git(index, 'add', '-A')
        tree = git(index, 'write-tree').decode('ascii').strip()
        working_changes = (git(index, 'diff-tree', '--no-renames', '--ignore-submodules=none', '--name-only', '-r',
                               '-z', head, tree).split(b'\0') if tree != head else [])
    dirty = {path.decode('utf-8', errors='replace') for path in (*staged[1::2], *working_changes)}
    dirty.discard('')
    return tree, dirty


def create_source_bundle(repo: Path, bundle: Path, commits: Sequence[str], *, exclude: str = '') -> None:
    """Write one bundle for the requested tips and an optional common base."""
    refs: list[str] = []
    try:
        for index, commit in enumerate(dict.fromkeys(commits)):
            suffix = f'-{index}' if index else ''
            ref = f'refs/cloud-gates/{bundle.parent.name}{suffix}'
            refs.append(ref)
            _ = gate.checked_git(repo, 'update-ref', ref, commit)
        prerequisite = ('^' + exclude,) if exclude else ()
        _ = gate.checked_git(repo, 'bundle', 'create', str(bundle), *refs, *prerequisite)
    finally:
        for ref in refs:
            _ = gate.checked_git(repo, 'update-ref', '-d', ref)


def require_selected_tree(repo: Path, tree: str, selected: gate.AllModules | gate.TreeSelection) -> None:
    if ((isinstance(selected, gate.TreeSelection) and tree != selected.tree)
            or not gate.matches_routed_gate_tree(repo, tree)):
        raise GateRefused('The checkout changed after the test selection')


def request_test_modules(repo: Path, tree: str, selected: gate.AllModules | gate.TreeSelection) -> list[str]:
    listing = gate.checked_git(repo, 'ls-tree', '-rz', '--full-tree', tree, '--', 'scripts/')
    modules: list[str] = []
    for name, entry in parse_tree_listing(listing).items():
        path = Path(name)
        if entry.kind != 'blob' or not is_test_module(name) or '__pycache__' in path.parts[:-1]:
            continue
        if len(path.parts) < 3:
            raise GateRequestRefused(f'test module must be in a suite folder under scripts/: {path.name}')
        modules.append(name)
    if isinstance(selected, gate.TreeSelection):
        paths = set(selected.paths)
        if not paths <= set(modules):
            raise GateRequestRefused('selected modules are absent from the tested tree')
        modules = [name for name in modules if name in paths]
    return sorted(modules, key=lambda name: Path(name).parts)


def lost_box_passes(text: str, modules: Sequence[str]) -> dict[str, float]:
    """Return the seconds of each requested module that passed on a box that AWS ended.

    A module with a red or stopped result on that box runs again on the next box with the first-run rules.
    """
    requested = set(modules)
    passed: dict[str, float] = {}
    red: set[str] = set()
    for line in text.splitlines():
        result = re.fullmatch(r'(\S+) exit=(-?\d+) seconds=(\d+\.\d+)( stopped)?', line)
        if result is None or 'scripts/' + result[1] not in requested:
            continue
        module = 'scripts/' + result[1]
        if int(result[2]) or result[4]:
            red.add(module)
        else:
            passed[module] = float(result[3])
    return {module: seconds for module, seconds in passed.items() if module not in red}


def spot_pass_source(repo: Path, folder: Path, head: str, tree: str) -> dict[str, object]:
    """Check the launch token and the Git source of a Spot log."""
    with suppress(OSError, ValueError, KeyError, TypeError):
        request = gate_availability.read(folder / 'request.json')
        launch = gate_availability.read(folder / 'launch.json')
        arguments = ledger.mapping(launch.get('arguments', {}))
        if (request.get('attempt') != folder.name or request.get('head') != head or request.get('tree') != tree
                or arguments.get('ClientToken') != f"{folder.name}-{launch.get('variant')}"):
            return {}
        commit = ledger.text(request, 'commit')
        if ('source_commit' in launch or 'source_tree' in launch or commit != head) and (
                launch.get('source_commit') != commit or launch.get('source_tree') != tree):
            return {}
        source = gate.git(repo, 'show', '-s', '--format=%H%n%T%n%P', '--end-of-options', commit)
        lines = source.stdout.strip().splitlines()
        if source.returncode or lines[:2] != [commit, tree] or (commit != head and lines[2:] != [head]):
            return {}
        result_path = folder / cloud_gate.RESULT_FILE
        if result_path.exists():
            result = gate_availability.read(result_path)
            if any(result.get(key) != request[key] for key in ('attempt', 'commit', 'tree')):
                return {}
        return request
    return {}


def lost_box(repo: Path, folder: Path, *, aws_ended: bool, head: str, tree: str) -> dict[str, object]:
    """Describe a box that ended with no gate result.

    A box that AWS ended keeps its passed modules, so the next box does not run them again.
    A box that failed for another cause keeps none.
    """
    launch = folder / 'launch.json'
    log = folder / 'gate.log'
    outcome = folder / 'outcome.json'
    saved = gate_availability.read(launch)
    passes: dict[str, float] = {}
    source: dict[str, object] = {}
    if aws_ended and log.exists():
        request = spot_pass_source(repo, folder, head, tree)
        if isinstance(request.get('modules'), list):
            with suppress(OSError):
                passes = lost_box_passes(log.read_text(), cast(list[str], request['modules']))
            source = {key: request[key] for key in ('commit', 'tree')}
    # The worker writes launch.json when AWS accepts the box, and gate.log when it reads a new push.
    ended = log if log.exists() else outcome
    return {'attempt': folder.name, 'region': saved.get('region', ''), 'zone': saved.get('zone', ''),
            'launched_at': int(launch.stat().st_mtime) if launch.exists() else 0,
            'ended_at': int(ended.stat().st_mtime) if ended.exists() else 0, 'aws_ended': aws_ended, **source,
            'kept': [{'module': module, 'seconds': seconds} for module, seconds in sorted(passes.items())]}


def verified_lost_boxes(repo: Path, root: Path, boxes: Sequence[dict[str, object]],
                        head: str, tree: str) -> list[dict[str, object]]:
    """Keep a saved pass only if its original request still matches the run."""
    verified: list[dict[str, object]] = []
    for box in boxes:
        if box.get('kept'):
            name = box.get('attempt')
            source = (spot_pass_source(repo, root / name, head, tree)
                      if box.get('aws_ended') is True and isinstance(name, str) and re.fullmatch(r'[0-9a-f]{32}', name) else {})
            if not source or any(box.get(key) != source[key] for key in ('commit', 'tree')):
                no_passes: list[dict[str, object]] = []
                box = {**box, 'kept': no_passes}
        verified.append(box)
    return verified


def keep_lost_passes(request: dict[str, object], lost_boxes: Sequence[dict[str, object]]) -> None:
    """Remove the modules that passed on the lost boxes from the next box's request.

    When every module passed, the next box runs them all, so a gate result always comes from a box.
    """
    if not lost_boxes:
        return
    modules = cast(list[str], request['modules'])
    passed = {ledger.text(entry, 'module') for box in lost_boxes for entry in ledger.rows(box, 'kept')}
    open_modules = [module for module in modules if module not in passed]
    if open_modules:
        request['modules'] = open_modules
    request[cloud_gate.LOST_BOXES] = list(lost_boxes)


def kept_jobs(request: dict[str, object]) -> tuple[gate.GateJobResult, ...]:
    """Return a passed result for each module that a lost box passed."""
    jobs: list[gate.GateJobResult] = []
    for module, (attempt, seconds) in sorted(cloud_gate.kept_passes(request).items()):
        _, suite, name = module.split('/', 2)
        jobs.append(gate.GateJobResult(suite, name, 0, seconds, f'Passed on AWS box {attempt} before AWS ended that box.\n',
                                       times=gate_record.NoModuleTimes(f'passed on AWS box {attempt}, which AWS ended')))
    return tuple(jobs)


def join_kept_passes(request: dict[str, object], run: gate.GateRun,
                     record: dict[str, object]) -> tuple[gate.GateRun, dict[str, object]]:
    """Add the lost boxes' passed modules to the run and to its buildlog record."""
    kept = kept_jobs(request)
    if not kept:
        return run, record
    joined = replace(run, jobs=kept + run.jobs, executions=kept + (run.executions or run.jobs))
    modules = cast(list[gate_record.ModuleRun], record['modules'])
    added = gate_record.module_runs(gate_box.execution_records(gate.GateRun(kept, 0.0, 0.0)), gate_record.slow_test_s())
    suites = cast(list[dict[str, object]], record.get('suites', []))
    named = {str(suite['suite']) for suite in suites}
    new_suites = [{'suite': suite, 'wall_s': max(job.seconds for job in kept if job.suite == suite), 'status': 0}
                  for suite in sorted({job.suite for job in kept} - named)]
    return joined, {**record, 'modules': [*modules, *added], 'suites': sorted([*suites, *new_suites], key=lambda suite: str(suite['suite']))}


def publish_first_counter(sidecar: Path, request: dict[str, object]) -> None:
    """Give the Builds page row a module count from the start, as a natedev run has.

    A retry keeps the count that the earlier box published. A failed write does not stop the run.
    """
    modules = request.get('modules')
    if not isinstance(modules, list) or not modules or not isinstance(progress_profile.read_counter(sidecar), progress_profile.NoCounter):
        return
    try:
        progress_profile.publish_counter(sidecar, progress_profile.ProgressCounter('modules', 0, len(cast(list[str], modules))))
    except OSError as error:
        print('Cloud gate module count was not written: ' + ' '.join(str(error).split()), file=sys.stderr, flush=True)


def prepare_request(repo: Path, folder: Path, mode: gate.SuiteMode, limit: float, *,
                    selected: gate.AllModules | gate.TreeSelection = gate.ALL_MODULES,
                    type_dirs: Sequence[str] = ()) -> dict[str, object]:
    head = gate.checked_git(repo, 'rev-parse', 'HEAD')
    tree, dirty = working_tree(repo)
    require_selected_tree(repo, tree, selected)
    if not dirty and gate.checked_git(repo, 'rev-parse', f'{head}^{{tree}}') != tree:
        raise GateRefused('The checkout changed during cloud request preparation')
    commit = gate.checked_git(repo, 'commit-tree', tree, '-p', head, '-m', 'Cloud gate snapshot') if dirty else head
    modules = request_test_modules(repo, tree, selected)
    origin_main = gate.checked_git(repo, 'rev-parse', 'refs/remotes/origin/main')
    origin = gate.checked_git(repo, 'remote', 'get-url', 'origin')
    from urllib.parse import urlsplit
    if urlsplit(origin).password or urlsplit(origin).query or ('://' in origin and urlsplit(origin).username):
        raise GateRequestRefused('The origin URL must contain no credential')
    folder.mkdir(parents=True, exist_ok=True)
    request: dict[str, object] = {'attempt': folder.name, 'commit': commit, 'head': head, 'tree': tree, 'dirty_paths': sorted(dirty), 'origin': origin,
        'origin_main': origin_main, 'clone_url': gate_availability.settings().text('clone_url'),
        'mode': mode.value, 'modules': modules, 'source_key': '',
        'expires': int(time.time()) + gate_availability.settings().whole('lifetime_minutes') * 60,
        'module_time_limit_s': min(limit, gate_availability.settings().number('module_time_limit_s'))}
    if isinstance(selected, gate.TreeSelection) and selected.imports:
        request.update(imports=list(selected.imports), split=True)
    if type_dirs and (checker := gate.type_checker_requirement()):
        # The box installs natedev's type checker and runs the check; natedev runs it when the result has none.
        request['type_dirs'] = list(type_dirs)
        request['type_checker'] = checker
    if mode is gate.SuiteMode.GATE and gate.used_reads_due():
        # The producer, List 643, Dec 1: used reads cost about 14% of the test CPU, so one merge gate each day records them.
        request['record_used_reads'] = True
        print('used reads: this run records them (no green merge gate run yet today)', flush=True)
    return request


class IncompatibleSavedGateRequest(ValueError):
    """The saved request cannot run the selected modules."""


def read_saved_request(repo: Path, path: Path, head: str, tree: str,
                       selected: gate.AllModules | gate.TreeSelection) -> dict[str, object]:
    request = gate_availability.read(path)
    if request.get('attempt', path.parent.name) != path.parent.name:
        raise ValueError('The saved request differs from the current cloud attempt')
    if cloud_gate.LOST_BOXES in request:
        request[cloud_gate.LOST_BOXES] = verified_lost_boxes(repo, path.parent.parent, ledger.rows(request, cloud_gate.LOST_BOXES), head, tree)
    modules = request_test_modules(repo, tree, selected)
    kept = cloud_gate.kept_passes(request) if isinstance(request.get('modules'), list) else {}
    if not set(kept) <= set(modules) or request.get('modules') != [module for module in modules if module not in kept]:
        raise IncompatibleSavedGateRequest('The saved request has a different module list')
    imports = list(selected.imports) if isinstance(selected, gate.TreeSelection) else []
    if request.get('imports', []) != imports:
        raise IncompatibleSavedGateRequest('The saved request has a different import list')
    return request


def gate_attempt_command(operation: Literal['--worker', '--cleanup'], folder: Path,
                         directory: Path, sidecar: Path, *, stop_timeout: float,
                         dispatch: AssignedCloudGate | cloud_gate.UnassignedCloudGate = cloud_gate.UNASSIGNED_CLOUD_GATE) -> list[str]:
    account = dispatch.binding.account_settings if isinstance(dispatch, AssignedCloudGate) else account_settings_path()
    arguments = [operation, str(folder), '--directory', str(directory), '--sidecar', str(sidecar),
                 '--settings', str(account)]
    if operation == '--cleanup':
        arguments.append('--cleanup-submission')
    if isinstance(dispatch, AssignedCloudGate):
        arguments.extend(('--placement-journal', str(dispatch.journal.path)))
    return cloud_gate.controller_service_command('scripts.aws_target.cloud_gate', arguments, gate_unit(folder),
                                      stop_timeout=stop_timeout)


def gate_unit(folder: Path) -> str:
    return 'cloud-gate-' + folder.name


def submit_attempt_cleanup(folder: Path, directory: Path, service: Callable[[Sequence[str]], int], *,
                           dispatch: AssignedCloudGate | cloud_gate.UnassignedCloudGate = cloud_gate.UNASSIGNED_CLOUD_GATE) -> bool:
    stop_timeout = cloud_gate.controller_stop_timeout(gate_availability.settings())
    command = gate_attempt_command('--cleanup', folder, directory, folder / 'reservation.cgroup',
                                   dispatch=dispatch, stop_timeout=stop_timeout)
    try:
        return run_gate_controller(command, gate_unit(folder), folder, stop_timeout, service, dispatch=dispatch) == 0
    except process_stop.GateControllerBusy:
        return False
    except (process_stop.GateControllerRegistrationFailed, process_stop.GateControllerStopFailed) as error:
        print(str(error), file=sys.stderr, flush=True)
        return False


def _start_reconcile_if_due(directory: Path, rows: Sequence[ledger.GateReservation],
                            service: Callable[[Sequence[str]], int]) -> None:
    now = int(time.time())
    if any(cloud_gate.cleanup_due(row, now) for row in rows):
        _ = service(cloud_gate.reconcile_command(directory))


type ReconcileStartWarningKey = tuple[str, int] | str


_reconcile_start_warnings: set[ReconcileStartWarningKey] = set()
_reconcile_start_warnings_lock = Lock()


def warn_reconcile_start_once(key: ReconcileStartWarningKey, error: Exception) -> None:
    """Warn once per CPU episode and attempt or GPU trial."""
    with _reconcile_start_warnings_lock:
        if key in _reconcile_start_warnings:
            return
        _reconcile_start_warnings.add(key)
    detail = ' '.join(str(error).split())
    with suppress(OSError):
        print(f'The cloud gate reconcile did not start: {detail}', file=sys.stderr, flush=True)


def reconcile_expired(episode: str, attempt: int) -> None:
    """Request reconciliation for an expired claim when cleanup is due."""
    try:
        directory, rows = _claim_bookings(episode, attempt)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        return
    try:
        now = int(time.time())
        if not any(row.expires <= now and cloud_gate.cleanup_due(row, now) for row in rows):
            return
        command = cloud_gate.reconcile_command(directory, start_only=True)
        timeout = gate_availability.settings().number('api_timeout_s')
        _, current = _claim_bookings(episode, attempt)
        if not any(row.expires <= now and ledger.gate_is_open(row) for row in current):
            return
        cloud_gate.start_reconcile_service(command, timeout)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, subprocess.SubprocessError) as error:
        warn_reconcile_start_once((episode, attempt), error)


def _dispatch_holder_ended(holder: placement.ClaimHolderIdentity) -> bool:
    if holder.host != store.host_name():
        return False
    current = process_start(holder.pid)
    return not (isinstance(current, Unreadable)
                or isinstance(current, Started) and current.start == holder.start_time)


def recover_attempt_controllers(folder: Path) -> None:
    """Stop pending controllers when the submission lock is free."""
    try:
        for controller in process_stop.GateController.pending_in(folder):
            try:
                controller.stop()
            except process_stop.GateControllerBusy:
                continue
            except process_stop.GateControllerStopFailed as error:
                print(str(error), file=sys.stderr, flush=True)
    except (OSError, ValueError, RecursionError) as error:
        print(str(error), file=sys.stderr, flush=True)


def reconcile_dispatch(binding: gate_dispatch.GateDispatchBinding) -> None:
    """Recover ended callers and start reconciliation for expired bookings."""
    try:
        record = gate_dispatch.GateDispatchJournal(binding.journal).read()
        if record.binding != binding or record.state != 'prelaunch':
            return
        if _dispatch_holder_ended(record.holder):
            for folder in record.folders:
                recover_attempt_controllers(folder)
        attempts = {folder.name for folder in record.folders}
        book = ledger.CostLedger(binding.directory)
        now = int(time.time())
        if not book.path.exists() or not any(
                row.attempt in attempts and row.expires <= now and cloud_gate.cleanup_due(row, now)
                for row in book.read_open_gate_evidence().gate_reservations):
            return
        command = cloud_gate.reconcile_command(binding.directory, start_only=True, account=binding.account_settings)
        cloud_gate.start_reconcile_service(command, gate_availability.settings().number('api_timeout_s'), existing_unit='cloud-gate-reconcile')
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, subprocess.SubprocessError) as error:
        key = (binding.claim.episode, placement.scaler_attempt_number(binding.claim.attempt))
        warn_reconcile_start_once(key, error)


def end_open_gates(directory: Path, service: Callable[[Sequence[str]], int]) -> None:
    """Start reconciliation for gates due for cleanup when the switch is off."""
    try:
        book = ledger.CostLedger(directory)
        if book.path.exists():
            _start_reconcile_if_due(directory, book.read_open_gate_evidence().gate_reservations, service)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f'The cloud gate reconcile did not start: {error}', file=sys.stderr, flush=True)


def settle_incompatible_attempt(folder: Path, book: ledger.CostLedger,
                                service: Callable[[Sequence[str]], int]) -> bool:
    def settled(*, cleanup_finished: bool) -> bool:
        row = saved_booking(book, folder.name)
        if row is not None:
            return not ledger.gate_is_open(row)
        return cleanup_finished and not (folder / 'launch.json').exists()

    if settled(cleanup_finished=False):
        return True
    # Use the old unit name so systemd refuses cleanup while its worker runs.
    return submit_attempt_cleanup(folder, book.directory, service) and settled(cleanup_finished=True)


def prepare(repo: Path, folder: Path, mode: gate.SuiteMode, limit: float, *,
            selected: gate.AllModules | gate.TreeSelection = gate.ALL_MODULES,
            gate_job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED,
            source: gate_source.CurrentFilesSource | gate_source.PublicCloneSource = gate_source.PUBLIC_CLONE_SOURCE,
            type_dirs: Sequence[str] = ()) -> dict[str, object]:
    request = prepare_request(repo, folder, mode, limit, selected=selected, type_dirs=type_dirs)
    commit, base = (ledger.text(request, key) for key in ('commit', 'origin_main'))
    if isinstance(source, gate_source.CurrentFilesSource):
        request['source_form'] = gate_source.SOURCE_FORM
        request['origin_main_tree'] = gate_source.git(repo, 'rev-parse', base + '^{tree}')
    elif int(gate.checked_git(repo, 'rev-list', '--count', commit, '--not', base)):
        bundle = folder / 'source.bundle'
        create_source_bundle(repo, bundle, (commit,), exclude=base)
        digest = sha256(bundle.read_bytes()).hexdigest()
        request['source_key'] = 'source/' + digest + '.bundle'
    if isinstance(gate_job, StepJob):
        request['gate_job'] = snapshot_codec.snapshot_value(gate_job)
    cloud_gate.save(folder / 'request.json', request)
    return request


def accepts_suite_mode(repo: Path, commit: str, mode: gate.SuiteMode) -> bool:
    """Read the tested enum without executing code from the tested commit.

    The commit must have the value that prepare sends as a SuiteMode member value.
    """
    for path in ('scripts/production/gate_routes.py', 'scripts/production/gate.py'):
        source = subprocess.run(['git', 'show', f'{commit}:{path}'], cwd=repo,
                                capture_output=True, text=True, check=False)
        if source.returncode:
            continue
        try:
            module = ast.parse(source.stdout)
        except SyntaxError:
            return False
        for definition in module.body:
            if isinstance(definition, ast.ClassDef) and definition.name == 'SuiteMode':
                return any(isinstance(row, (ast.Assign, ast.AnnAssign)) and isinstance(row.value, ast.Constant)
                           and row.value.value == mode.value for row in definition.body)
    return False


def old_candidate_reason(mode: gate.SuiteMode) -> str:
    """Tell the owner of a commit without the current SuiteMode values to merge main."""
    return f'The tested commit does not read SuiteMode value {mode.value!r}. Merge main first.'


def run_user_service(command: Sequence[str]) -> int:
    environment = process_stop.user_systemd_environment()
    if '--worker' not in command:
        return subprocess.call(command, env=environment)

    prefix = f'--setenv={process_stop.GATE_CONTROLLER_ENV}='
    record, = (Path(word.removeprefix(prefix)) for word in command if word.startswith(prefix))
    started = record.with_suffix('.started')
    try:
        process: subprocess.Popen[str] = subprocess.Popen(
            command, env=environment, stderr=subprocess.PIPE, text=True, errors='replace')
    except OSError as error:
        raise GateRequestRefused(f'The AWS gate controller could not start. {error}') from error
    diagnostics: list[str] = []
    with process:
        assert process.stderr is not None
        stderr = cast(TextIO, process.stderr)
        try:
            for line in stderr:
                print(line, end='', file=sys.stderr, flush=True)
                if not started.exists():
                    diagnostics.append(line)
            status = process.wait()
        except BaseException:
            process.kill()
            raise
    # systemd reserves exit codes from 200 for failures before the service process starts.
    submitted = any(line.startswith('Running as unit: ') for line in diagnostics)
    if status > 0 and not started.exists() and (status >= 200 or not submitted):
        detail = ' '.join(''.join(diagnostics).split())
        message = f'The AWS gate controller could not start. systemd-run exited with status {status}.'
        raise GateRequestRefused(f'{message} {detail}'.rstrip())
    return status


def run(repo: Path, *, mode: gate.SuiteMode, full: bool, module_time_limit_s: float,
        selected: gate.AllModules | gate.TreeSelection = gate.ALL_MODULES,
        gate_job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED,
        service: Callable[[Sequence[str]], int] = run_user_service,
        dispatch: AssignedCloudGate | cloud_gate.UnassignedCloudGate = cloud_gate.UNASSIGNED_CLOUD_GATE,
        type_dirs: Sequence[str] = (), daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT) -> cloud_gate.CloudDeclined | CloudCompleted:
    # Record the final failure here so worker replies and service errors produce one row.
    directory = (dispatch.binding.directory if isinstance(dispatch, AssignedCloudGate)
                 else target_config.ssh_target_state_directory('aws'))
    attempt = CloudAttempt(directory, mode, gate_job=gate_job, dispatch=dispatch, daily_limit=daily_limit)
    try:
        outcome = run_cloud(repo, mode=mode, full=full, module_time_limit_s=module_time_limit_s,
                            selected=selected, service=service, attempt=attempt, type_dirs=type_dirs)
    except gate.AwsGateLaunchPending:
        raise
    except (OSError, ValueError, KeyError, TypeError, AwsUnavailable, subprocess.SubprocessError,
            GateRefused, affected_modules.GraphError) as error:
        if isinstance(dispatch, AssignedCloudGate) and isinstance(dispatch.outcome, CloudCompleted):
            detail = ' '.join(str(error).split())
            print(f'Warning: AWS gate result handling failed. {detail}', file=sys.stderr, flush=True)
            return dispatch.outcome
        outcome = cloud_gate.CloudDeclined(str(error), 'run_ends' if isinstance(error, GateRequestRefused) else 'temporary')
    if isinstance(outcome, cloud_gate.CloudDeclined):
        if attempt.interruptions:
            cause = 'AWS machine loss' if attempt.lost_verdict else 'Spot interruption'
            outcome = replace(outcome, reason=f'{cause} on {attempt.interruptions} attempts; ' + outcome.reason)
        row: dict[str, object] = {'time': time.time(), 'attempt': attempt.identifier,
            'instance_type': '', 'vcpus': 0, 'result': 'fallback', 'mode': attempt.mode.value, 'region': '',
            'availability_zone': '', 'error_code': cloud_gate.launch_error_code(outcome.reason), 'reason': outcome.reason,
            'spot_price_reads': [], 'dropped_offers': []}
        if attempt.outcome_path is not None:
            with suppress(OSError, ValueError, KeyError, TypeError):
                worker_outcome = gate_availability.read(attempt.outcome_path)
                for key in (ledger.GATE_COST_LEDGER_LOCKS_FIELD, 'spot_price_reads', 'dropped_offers'):
                    if key in worker_outcome:
                        with suppress(ValueError, KeyError, TypeError):
                            row[key] = ledger.rows(worker_outcome, key)
                if 'launch_unknown' in worker_outcome:
                    row['launch_unknown'] = ledger.mapping(worker_outcome['launch_unknown'])
        try:
            cloud_gate.append_launch(attempt.directory, row, gate_job=attempt.gate_job)
        except OSError as error:
            detail = ' '.join(str(error).split())
            print('Cloud gate fallback row was not written: ' + detail, file=sys.stderr, flush=True)
    return outcome


def cloud_attempt_slot(repo: Path, sidecar: Path, attempt: CloudAttempt,
                       gate_job: StepJob | GateJobNotRecorded) -> AbstractContextManager[CloudReservation]:
    if isinstance(attempt.dispatch, AssignedCloudGate):
        path = os.environ.get('BUILDLOG_PLACEMENT_SIDECAR')
        return nullcontext(CloudReservation(Path(path) if path else sidecar))
    return cloud_reservation(repo, sidecar, attempt.mode, gate_job=gate_job)


def reconcile_previous_dispatch(record: gate_dispatch.GateDispatchRecord, service: Callable[[Sequence[str]], int]) -> bool:
    """Use the saved journal to reconcile an ended caller's bookings."""
    binding = record.binding
    journal = gate_dispatch.GateDispatchJournal(binding.journal)
    holder = record.holder
    for folder in record.folders:
        recover_attempt_controllers(folder)
    if not isinstance(journal.settle(binding.claim, holder), placement.DispatchPathPending):
        return True
    with journal.lock(wait=False) as access:
        if access is LockResult.BUSY:
            return False
    book = ledger.CostLedger(binding.directory)
    if not book.path.exists():
        return False
    open_attempts = {row.attempt for row in book.read_open_gate_evidence().gate_reservations if ledger.gate_is_open(row)}
    dispatch = AssignedCloudGate(binding, holder)
    for folder in record.folders:
        if folder.name in open_attempts:
            _ = submit_attempt_cleanup(folder, binding.directory, service, dispatch=dispatch)
    return not isinstance(journal.settle(binding.claim, holder), placement.DispatchPathPending)


@dataclass(frozen=True)
class AwsGateRequestWait:
    claim_id: str
    record_path: Path
    # The queue removes the journal of a closed dispatch, so the waiter keeps the result path (List 2718).
    result_path: Path | None = None


@dataclass(frozen=True)
class SavedAwsGateResult:
    attempt: str
    run: gate.GateRun


def _saved_aws_gate_result(path: Path | None) -> SavedAwsGateResult | None:
    if path is None:
        return None
    with suppress(FileNotFoundError):
        saved = gate_availability.read(path)
        result = saved.get('result')
        if result is not None:
            return SavedAwsGateResult(ledger.text(saved, 'attempt'), gate_box.decode_run(result))
    return None


def check_aws_gate_request(state: AwsGateRequestWait) -> tuple[
        AwsGateRequestWait, gate_dispatch.GateDispatchRecord | None,
        SavedAwsGateResult | Literal['still live', 'ended with no result']]:
    """Check the saved holder and its result without taking a lock."""
    journal = gate_dispatch.GateDispatchJournal(state.record_path)
    try:
        record = journal.read()
        ended = record.state != 'prelaunch' or _dispatch_holder_ended(record.holder)
        if ended and record.state == 'prelaunch':
            # Read the final folder list after the caller exits.
            record = journal.read()
    except FileNotFoundError:
        # A removed journal names a closed dispatch; only its saved result remains.
        saved = _saved_aws_gate_result(state.result_path)
        return state, None, 'ended with no result' if saved is None else saved
    if record.binding.claim.claim_id != state.claim_id:
        raise ledger.LedgerUnavailable('The saved AWS request names a different dispatch')
    if record.folders:
        state = replace(state, result_path=record.folders[0].parent / f'{state.claim_id}.json')
    saved = _saved_aws_gate_result(state.result_path)
    if saved is not None:
        return state, record, saved
    return state, record, 'ended with no result' if ended else 'still live'


def wait_for_aws_gate_result(state: AwsGateRequestWait, service: Callable[[Sequence[str]], int],
                             deadline: float, poll_s: float) -> CloudCompleted | None:
    """Wait for a verdict or for the prior dispatch to close."""
    while True:
        state, record, outcome = check_aws_gate_request(state)
        if isinstance(outcome, SavedAwsGateResult):
            count = sum(job.kind is gate.GateJobKind.TEST_MODULE for job in outcome.run.jobs)
            unit = 'module' if count == 1 else 'modules'
            verdict = 'passed' if outcome.run.passed else 'failed'
            print(f'AWS gate: shared result from claim {state.claim_id} (gate-{outcome.attempt}). '
                  + f'The gate {verdict} with {count} {unit}.', flush=True)
            return CloudCompleted(outcome.run)
        if outcome == 'ended with no result' and (
                record is None or record.state != 'prelaunch' or reconcile_previous_dispatch(record, service)):
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise gate.AwsGateLaunchPending('The gate request expired while the earlier AWS dispatch was open')
        time.sleep(min(poll_s, remaining))


def claim_aws_gate_request(dispatch: AssignedCloudGate, identity: dict[str, object],
                           service: Callable[[Sequence[str]], int]) -> CloudCompleted | None:
    """Claim the request or receive the current holder's verdict."""
    key = sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    path = dispatch.journal.path.parent / f'aws-gate-request-{key}.json'
    values = cloud_gate.settings()
    deadline = time.monotonic() + values.whole('lifetime_minutes') * 60
    poll_s = values.number('result_poll_s')
    while True:
        with exclusive(path.with_suffix('.lock')):
            try:
                prior = gate_dispatch.GateDispatchBinding.read(path)
            except FileNotFoundError:
                prior = None
            if (prior is None or prior.claim == dispatch.binding.claim
                    or gate_dispatch.GateDispatchJournal(prior.journal).previous_dispatch_closed(prior)):
                cloud_gate.save(path, ledger.mapping(snapshot_codec.snapshot_value(dispatch.binding)))
                dispatch.request = path
                return None
        state = AwsGateRequestWait(prior.claim.claim_id, prior.journal)
        outcome = wait_for_aws_gate_result(state, service, deadline, poll_s)
        if outcome is not None:
            return outcome


def save_aws_gate_result(current: Path, dispatch: AssignedCloudGate) -> None:
    # The caller may have a verified result even if the buildlog import fails.
    if isinstance(dispatch.outcome, CloudCompleted):
        cloud_gate.save(current, {**gate_availability.read(current), 'result': gate_box.encode_run(dispatch.outcome.run)})


def release_aws_gate_request(dispatch: AssignedCloudGate) -> None:
    """Remove the request file and its lock file when they still name this settled dispatch (List 2718)."""
    path = dispatch.request
    if path is None:
        return
    lock_path = path.with_suffix('.lock')
    try:
        with exclusive(lock_path, wait=False) as access:
            if access is LockResult.BUSY:
                return
            try:
                saved = gate_dispatch.GateDispatchBinding.read(path)
            except FileNotFoundError:
                return
            if saved != dispatch.binding:
                return
            path.unlink()
            # exclusive() opens the path again when its holder removed the file, so the lock stays safe.
            lock_path.unlink(missing_ok=True)
    except (OSError, ValueError) as error:
        print(f'The AWS gate request file stays. {error}', file=sys.stderr, flush=True)


def read_split(folder: Path, outcome: dict[str, object]) -> cloud_gate.CloudSplitRequired:
    # Older controllers saved the lists separately from the worker outcome.
    plan = outcome if 'parts' in outcome else gate_availability.read(folder / 'split-plan.json')
    first, second = ledger.rows(plan, 'parts')
    return cloud_gate.CloudSplitRequired(parts=(tuple(cast(list[str], first['modules'])),
                                     tuple(cast(list[str], second['modules']))))


def split_gate_finished(root: Path, folder: Path) -> bool:
    if _outcome_imported(folder):
        return True
    # Older controllers marked the failed part instead of the plan.
    for number in (1, 2):
        with suppress(FileNotFoundError):
            part = gate_availability.read(folder / f'part-{number}.json')
            if _outcome_imported(root / ledger.text(part, 'attempt')):
                cloud_gate.save(folder / 'imported.json', {'id': 'gate-' + folder.name})
                return True
    return False


def _unfinished_modules(run: gate.GateRun) -> tuple[str, ...]:
    """Running jobs carry the report header. Pending jobs carry the full report."""
    if not run.time_limit_report:
        return ()
    reasons = (run.time_limit_report.partition('\n')[0], run.time_limit_report)
    return tuple(f'scripts/{job.suite}/{job.module}' for job in run.jobs
                 if job.kind is gate.GateJobKind.TEST_MODULE and job.killed_for and job.killed_for in reasons)


def complete_split_gate(folder: Path, parts: Sequence[CloudPartCompleted], mode: gate.SuiteMode,
                        dispatch: AssignedCloudGate | cloud_gate.UnassignedCloudGate) -> CloudCompleted:
    first = parts[0]
    starts = [datetime.fromisoformat(ledger.text(part.record, 'started_at')).timestamp() for part in parts]
    ends = [datetime.fromisoformat(ledger.text(part.record, 'ended_at')).timestamp() for part in parts]
    start, end = min(starts), max(ends)
    run = first.run
    for part in parts[1:]:
        run = gate.combine_gate_runs(run, part.run, seconds=end - start)
    boxes: list[dict[str, object]] = []
    for number, part in enumerate(parts, 1):
        launch = gate_availability.read(part.folder / 'launch.json')
        instance = ledger.text(launch, 'instance')
        size = ledger.text(ledger.mapping(launch['arguments']), 'InstanceType')
        zone = ledger.text(launch, 'zone')
        verdict = 'red' if part.record['status'] else 'green'
        box = f'{instance} ({size}, {zone})'
        print(f'AWS gate part {number} ran on {box} in {part.run.seconds:.2f} s. The result is {verdict}.', flush=True)
        boxes.append({'attempt': part.folder.name, 'instance': instance, 'instance_type': size,
                      'zone': zone, 'seconds': part.run.seconds, 'verdict': verdict})
    commit, tree = (ledger.text(first.record, key) for key in ('sha', 'tree'))
    host = store.host_name()
    record = gate_box.completion_record(run, folder.name, commit, tree, host, start, end, mode.value)
    # This record represents multiple boxes. Do not use it as timing for one vCPU count.
    del record['vcpus']
    record.update({key: first.record[key] for key in ('head', 'dirty', 'dirty_paths', 'dirty_path_count') if key in first.record})
    # Keep the guest timing data and number repeated executions across boxes.
    modules = [module for part in parts for module in ledger.rows(part.record, 'modules')]
    for module, execution in zip(modules, ledger.rows(record, 'modules'), strict=True):
        module['attempt'] = execution['attempt']
    record.update(max_jobs=0, modules=modules,
                  tests_run=sum(ledger.instant(part.record, 'tests_run') for part in parts))
    result: dict[str, object] = {'attempt': folder.name, 'commit': commit, 'tree': tree, 'host': host,
                                'verdict': 'pass' if run.passed else 'fail', 'gate_s': run.seconds,
                                'gate': gate_box.encode_run(run), 'record': record, 'boxes': boxes}
    completed = CloudCompleted(run)
    if isinstance(dispatch, AssignedCloudGate):
        dispatch.outcome = completed
    import_record(folder, result)
    return completed


def attempt_launch_switch(dispatch: AssignedCloudGate | cloud_gate.UnassignedCloudGate) -> CloudGateSwitch:
    """Read the switch of the registry that placed the gate.

    The queue service writes its live registry into the binding of an assigned gate.
    The command's CONF_DIR can name a private registry, which cannot turn AWS off for its own run (List 2576).
    """
    if isinstance(dispatch, AssignedCloudGate):
        return cloud_gate_launch_switch(conf.read(dispatch.binding.registry))
    return cloud_gate_launch_switch()


def saved_gate_selection(request: dict[str, object], previous: dict[str, object],
                         tree: str) -> gate.AllModules | gate.TreeSelection:
    """Keep the original claim key, including the modules that passed before a Spot retry."""
    if previous.get('attempt') == request['attempt']:
        if previous.get('modules') == 'all':
            return gate.ALL_MODULES
        if isinstance(previous.get('modules'), list):
            return gate.TreeSelection(tuple(cast(list[str], previous['modules'])), tree,
                                      tuple(cast(list[str], previous.get('imports', []))))
    modules = cast(list[str], request['modules'])
    return gate.TreeSelection((*modules, *cloud_gate.kept_passes(request)), tree,
                              tuple(cast(list[str], request.get('imports', []))))


def gate_to_finish(root: Path, previous: dict[str, object], head: str, tree: str,
                   attempt: CloudAttempt, full: bool) -> dict[str, object]:
    """Prefer the controller that wait.sh named. A later launch can replace the current pointer."""
    record = os.environ.get(waits.WAIT_RESUME_ENV)
    resume = root / Path(record).parent.name if record and Path(record).parent.parent == root.resolve() else None
    dispatch = attempt.dispatch
    claim = dispatch.binding.claim.claim_id if isinstance(dispatch, AssignedCloudGate) else None

    def candidates() -> Generator[Path]:
        if resume is not None:
            yield resume
            return
        latest = previous.get('attempt')
        if isinstance(latest, str):
            yield root / latest
        if root.exists():
            for folder in root.iterdir():
                if folder.name != latest and re.fullmatch('[0-9a-f]{32}', folder.name):
                    yield folder

    for folder in candidates():
        if folder.is_symlink() or (folder / 'imported.json').exists():
            continue
        try:
            if folder != resume:
                if gate_availability.read(folder / 'outcome.json').get('status') != 'complete':
                    continue
            request = gate_availability.read(folder / 'request.json')
            if (request.get('head') != head or request.get('tree') != tree
                    or request.get('attempt') != folder.name or request.get('placement_claim') != claim
                    or request.get('mode') != attempt.mode.value or request.get('full') != full):
                continue
            if request.get('deadline_part'):
                # The split plan owns both parts. Resume it through its original selection.
                if folder != resume:
                    continue
                plan = root / ledger.text(previous, 'attempt')
                if not any((plan / part).exists() and gate_availability.read(plan / part).get('attempt') == folder.name
                           for part in ('part-1.json', 'part-2.json', 'rest-1.json', 'rest-2.json')):
                    continue
                request = gate_availability.read(plan / 'request.json')
                if request.get('head') != head or request.get('tree') != tree:
                    continue
            if folder != resume and (request.get('named_modules') or
                    isinstance(attempt.gate_job, StepJob) and attempt.gate_job.step == 'test-modules'):
                continue
            return request
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            continue
    return {}


def run_cloud(repo: Path, *, mode: gate.SuiteMode, full: bool, module_time_limit_s: float,
              service: Callable[[Sequence[str]], int], attempt: CloudAttempt,
              selected: gate.AllModules | gate.TreeSelection = gate.ALL_MODULES,
              type_dirs: Sequence[str] = ()) -> cloud_gate.CloudDeclined | CloudCompleted:
    switch = attempt_launch_switch(attempt.dispatch)
    if not isinstance(switch, AwsOn):
        reason = cloud_gate_off_reason(switch)
        end_open_gates(attempt.directory, service)
        return cloud_gate.CloudDeclined(reason, 'aws_closed')
    if isinstance(key_refusal.read(attempt.directory), key_refusal.KeyRefused):
        return cloud_gate.CloudDeclined(key_refusal.REFUSED_REASON, 'aws_closed')
    dispatch = attempt.dispatch
    root = Path(gate.checked_git(repo, 'rev-parse', '--path-format=absolute', '--git-path', 'cloud-gates'))
    with ExitStack() as locks:
        if not isinstance(dispatch, AssignedCloudGate):
            _ = locks.enter_context(control_lock(root))
        current = root / 'current.json'
        if isinstance(dispatch, AssignedCloudGate):
            current = root / f'{dispatch.binding.claim.claim_id}.json'
        tree, _dirty = working_tree(repo)
        require_selected_tree(repo, tree, selected)
        head = gate.checked_git(repo, 'rev-parse', 'HEAD')
        previous = gate_availability.read(current) if current.exists() else {}
        recovery = gate_to_finish(root, previous, head, tree, attempt, full)
        if recovery:
            selected = saved_gate_selection(recovery, previous, tree)
        elif not (attempt.directory / 'gate-deployment.json').exists() and (
                isinstance(dispatch, AssignedCloudGate) or not current.exists()):
            return cloud_gate.CloudDeclined('image or stack is absent', 'aws_closed')
        identity: dict[str, object] = {'tree': tree, 'commit': head,
                                      'mode': mode.value, 'full': full, 'module_time_limit_s': module_time_limit_s,
                                      'modules': list(selected.paths) if isinstance(selected, gate.TreeSelection) else 'all',
                                      'selection_tree': selected.tree if isinstance(selected, gate.TreeSelection) else 'all'}
        if isinstance(selected, gate.TreeSelection) and selected.imports:
            identity['imports'] = list(selected.imports)
        if isinstance(dispatch, AssignedCloudGate):
            shared = claim_aws_gate_request(dispatch, identity, service)
            if shared is not None:
                dispatch.outcome = shared
                return shared
            _ = locks.enter_context(control_lock(root))
            _ = locks.callback(save_aws_gate_result, current, dispatch)
        submit = partial(run_cloud_request, repo, root, mode=mode, full=full,
                         module_time_limit_s=module_time_limit_s, service=service, attempt=attempt)
        outcome = submit(current, identity, selected=selected, type_dirs=type_dirs, recovery=recovery)
        parts: Sequence[tuple[str, ...] | CloudPartCompleted]
        if isinstance(outcome, cloud_gate.CloudSplitRequired):
            modules = request_test_modules(repo, tree, selected)
            if not all(outcome.parts) or sorted(module for part in outcome.parts for module in part) != sorted(modules):
                raise ValueError('The saved AWS split has a different module list')
            parts = outcome.parts
            print('The slow-box estimate exceeds the launch budget. Run the gate on two boxes.', flush=True)
        elif isinstance(outcome, CloudPartCompleted):
            parts = (outcome,)
        else:
            return outcome

        folder = root / attempt.identifier
        completed: list[CloudPartCompleted] = []
        previous_part: Path | None = current if isinstance(outcome, CloudPartCompleted) else None

        def run_part(path: Path, paths: tuple[str, ...], checks: Sequence[str]) -> cloud_gate.CloudDeclined | CloudCompleted:
            nonlocal previous_part
            part_identity = {**identity, 'modules': list(paths), 'selection_tree': tree}
            _ = part_identity.pop('imports', None)
            result = submit(path, part_identity, selected=gate.TreeSelection(paths, tree),
                            type_dirs=checks, deadline_part=True, previous_part=previous_part)
            previous_part = path
            return result

        for number, part in enumerate(parts, 1):
            outcome = (part if isinstance(part, CloudPartCompleted) else
                       run_part(folder / f'part-{number}.json', part, type_dirs if number == 1 else ()))
            if isinstance(outcome, CloudPartCompleted) and (unfinished := _unfinished_modules(outcome.run)):
                print(f'AWS gate part {number} reached the time limit. Run {len(unfinished)} unfinished modules on another box.',
                      flush=True)
                run = outcome.run
                pending = set(unfinished)
                finished = tuple(job for job in run.jobs if job.kind is not gate.GateJobKind.TEST_MODULE
                                 or f'scripts/{job.suite}/{job.module}' not in pending)
                completed.append(replace(outcome, run=replace(run, jobs=finished, executions=run.executions or run.jobs,
                                                               time_limit_report='')))
                outcome = run_part(folder / f'rest-{number}.json', unfinished, ())
            if isinstance(outcome, cloud_gate.CloudDeclined):
                reason = f'AWS gate part {number} did not complete. {outcome.reason}'
                if completed or isinstance(outcome, CloudMachineFailure):
                    return CloudMachineFailure(reason, outcome.decline_kind)
                return replace(outcome, reason=reason)
            if not isinstance(outcome, CloudPartCompleted):
                cloud_gate.save(folder / 'imported.json', {'id': 'gate-' + folder.name})
                return outcome
            completed.append(outcome)
        return complete_split_gate(folder, completed, mode, dispatch)


def run_cloud_request(repo: Path, root: Path, current: Path, identity: dict[str, object], *,
                      mode: gate.SuiteMode, full: bool, module_time_limit_s: float,
                      service: Callable[[Sequence[str]], int], attempt: CloudAttempt,
                      selected: gate.AllModules | gate.TreeSelection, type_dirs: Sequence[str],
                      recovery: dict[str, object] | None = None,
                      deadline_part: bool = False, previous_part: Path | None = None) -> cloud_gate.CloudDeclined | CloudCompleted:
    directory = attempt.directory
    command_job = attempt.gate_job
    dispatch = attempt.dispatch
    attempt.outcome_path = None
    assigned = isinstance(dispatch, AssignedCloudGate)
    deployment_path = directory / 'gate-deployment.json'
    head, tree = (ledger.text(identity, key) for key in ('commit', 'tree'))
    previous = gate_availability.read(current) if current.exists() else {}
    if recovery:
        if previous.get('attempt') != recovery['attempt']:
            previous = {'attempt': recovery['attempt'], 'gate_job': recovery.get('gate_job')}
        previous.update(identity)
        if assigned and not current.exists():
            cloud_gate.save(current, previous)
    same_request = all(previous.get(key) == value for key, value in identity.items())
    resumed_part = previous if deadline_part and same_request else {}
    book = ledger.CostLedger(directory)
    folder = root / ledger.text(previous, 'attempt') if same_request else root / uuid4().hex
    if same_request:
        finish_resumed_controller(folder)
    result_path = folder / 'outcome.json'
    try:
        saved_result = gate_availability.read(result_path) if result_path.exists() else {}
    except (ValueError, KeyError, TypeError) as error:
        if not same_request or not isinstance(retry_missing_verdict(folder, book, str(error)), CloudMachineFailure):
            raise
        saved_result = gate_availability.read(result_path)
    if (same_request and saved_result.get('status') == cloud_gate.SPLIT_REQUIRED
            and ('parts' in saved_result or (folder / 'split-plan.json').exists())
            and not split_gate_finished(root, folder)):
        attempt.identifier = folder.name
        return read_split(folder, saved_result)
    booking = saved_booking(book, folder.name) if same_request and saved_result.get('status') != 'complete' else None
    ended = booking is not None and not ledger.gate_is_open(booking)
    launch_path = folder / 'launch.json'
    track_send = (same_request and saved_result.get('status') != 'complete'
                  and (deadline_part or bool(previous.get('retry_launch'))))
    launch = gate_availability.read(launch_path) if track_send and launch_path.is_file() else {}
    sent = 'arguments' in launch or 'instance' in launch
    no_verdict = saved_result.get('status') in (None, 'pending', 'fallback', gate_dispatch.AWS_CLOSED)
    lost_send = folder if sent and ended and no_verdict else None
    saved_request: dict[str, object] = {}
    if (same_request and lost_send is None and (recovery or not assigned or saved_result.get('status') == 'complete')
            and (folder / 'request.json').exists()):
        try:
            saved_request = read_saved_request(repo, folder / 'request.json', head, tree, selected)
        except IncompatibleSavedGateRequest:
            if not assigned and not settle_incompatible_attempt(folder, book, service):
                attempt.identifier = folder.name
                attempt.gate_job = cloud_gate.saved_gate_job(previous)
                return cloud_gate.CloudDeclined('The incompatible cloud attempt has not ended')
            same_request = False
            ended = False
            folder = root / uuid4().hex
            result_path = folder / 'outcome.json'
            saved_result = {}
        except (OSError, ValueError, KeyError, TypeError):
            if not ended and saved_result.get('status') in (None, 'pending'):
                raise
    if same_request and saved_result.get('status') == 'complete' and not _outcome_imported(folder):
        try:
            request = saved_request
            saved_attempt = request.setdefault('attempt', folder.name)
            if (request.get('tree') != identity['tree'] or request.get('head') != identity['commit']
                    or saved_attempt != folder.name):
                raise ValueError('The saved request differs from the current cloud attempt')
            row = outcome_result(folder, saved_result)
        except (OSError, ValueError, KeyError, TypeError) as error:
            if isinstance(retry_missing_verdict(folder, book, str(error)), CloudMachineFailure):
                saved_result = gate_availability.read(result_path)
        else:
            attempt.identifier = folder.name
            attempt.gate_job = cloud_gate.saved_gate_job(previous)
            with cloud_attempt_slot(repo, folder / 'reservation.cgroup', attempt, command_job) as reservation:
                outcome = _complete_outcome(repo, folder, request, row, book, dispatch=dispatch)
                reservation.status = int(isinstance(outcome, CloudCompleted) and not outcome.run.passed)
            if not isinstance(outcome, CloudMachineFailure):
                return outcome
            saved_result = gate_availability.read(result_path)
    if not deployment_path.exists():
        return cloud_gate.CloudDeclined('image or stack is absent', 'aws_closed')
    account = dispatch.binding.account_settings if isinstance(dispatch, AssignedCloudGate) else account_settings_path()
    home = conf.read(account).text('region')
    _ = gate_regions(home)
    deployment = gate_deployment(deployment_path, home)
    regional = ledger.rows(deployment, 'regions')[0]
    if not regional.get('image') or not regional.get('template'):
        return cloud_gate.CloudDeclined('image or stack is absent', 'aws_closed')
    retrying = lost_send is not None or (same_request and saved_result.get('status') not in (
        'complete', 'fallback', gate_dispatch.AWS_CLOSED, gate_dispatch.RUN_WORD_REFUSED) and (
        bool(previous.get('retry_launch')) or retryable_cloud_failure(saved_result) is not cloud_gate.RetryableCloudFailure.NONE))
    if not retrying and (ended or result_path.exists() and saved_result.get('status') != 'pending'):
        if same_request and sent and not ended:
            reason = ('The earlier AWS gate part box has not ended' if deadline_part
                      else 'The earlier AWS gate box has not ended')
            return CloudMachineFailure(reason)
        folder = root / uuid4().hex
        saved_request = {}
    elif same_request:
        attempt.gate_job = cloud_gate.saved_gate_job(previous)
    attempt.identifier = folder.name
    folder.mkdir(parents=True, exist_ok=True)
    retry_launch = ledger.mapping(previous.get('retry_launch', {})) if retrying else {}
    first_part = gate_availability.read(previous_part) if previous_part is not None else {}
    retry_state = previous if retrying else resumed_part
    retry_counts = retry_state or first_part
    attempt.interruptions = int(str(retry_counts.get('spot_interruptions', 0)))
    counted_interruption = str(retry_state.get('counted_interruption', ''))
    box_failures = int(str(retry_counts.get('box_failures', 0)))
    counted_box_failure = str(retry_state.get('counted_box_failure', ''))
    last_box_failure = str(retry_state.get('last_box_failure', ''))
    lost_boxes = (verified_lost_boxes(repo, root, ledger.rows(retry_state, cloud_gate.LOST_BOXES), head, tree)
                  if cloud_gate.LOST_BOXES in retry_state else [])
    first_part_losses = ledger.rows(first_part, cloud_gate.LOST_BOXES) if cloud_gate.LOST_BOXES in first_part else ()
    attempt.lost_verdict = any(box.get('missing_verdict') is True for box in (*first_part_losses, *lost_boxes))
    values = gate_availability.settings()
    retry_limit = values.whole('spot_interruption_retries')
    box_retry_limit = values.whole('box_failure_retries')
    retry_limit = min(retry_limit, int(str(retry_counts.get('spot_retry_limit', retry_limit))))
    box_retry_limit = min(box_retry_limit, int(str(retry_counts.get('box_retry_limit', box_retry_limit))))
    with cloud_attempt_slot(repo, folder / 'reservation.cgroup', attempt, command_job) as reservation:
        while True:
            state: dict[str, object] = {'attempt': folder.name, **identity,
                'gate_job': snapshot_codec.snapshot_value(attempt.gate_job),
                'spot_interruptions': attempt.interruptions, 'counted_interruption': counted_interruption,
                'retry_launch': retry_launch, 'spot_retry_limit': retry_limit,
                'box_failures': box_failures, 'counted_box_failure': counted_box_failure,
                'box_retry_limit': box_retry_limit, 'last_box_failure': last_box_failure, cloud_gate.LOST_BOXES: lost_boxes}
            cloud_gate.save(current, state)
            result_path = folder / 'outcome.json'
            attempt.outcome_path = result_path
            result = gate_availability.read(result_path) if result_path.exists() else {}
            failure = retryable_cloud_failure(result)
            if folder == lost_send:
                # Reconciliation ended this send without a verdict. A new send needs another retry.
                failure = cloud_gate.RetryableCloudFailure.LOST
                outcome = CloudMachineFailure('The AWS launch ended without a trusted verdict')
            elif failure is not cloud_gate.RetryableCloudFailure.NONE:
                outcome = CloudMachineFailure(ledger.text(result, 'reason'))
            else:
                if not (folder / 'launch.json').exists():
                    if attempt.interruptions > retry_limit:
                        reservation.status = 0
                        return CloudMachineFailure('The Spot interruption retry limit is reached', 'aws_closed')
                    if box_failures > box_retry_limit:
                        reservation.status = 0
                        return CloudMachineFailure(f'The box failure retry limit is reached: {last_box_failure}', 'aws_closed')
                    # A retry launches a new box, so it reads the switch again.
                    switch = attempt_launch_switch(dispatch)
                    if not isinstance(switch, AwsOn):
                        reservation.status = 0
                        decline = CloudMachineFailure if attempt.interruptions or box_failures else cloud_gate.CloudDeclined
                        return decline(cloud_gate_off_reason(switch), 'aws_closed')
                stop_timeout = cloud_gate.controller_stop_timeout(values)
                command = gate_attempt_command('--worker', folder, directory, reservation.sidecar,
                                               dispatch=dispatch, stop_timeout=stop_timeout)
                saved_deployment = folder / 'deployment.json'
                attempt_deployment = gate_availability.read(saved_deployment) if saved_request and saved_deployment.is_file() else deployment
                request = saved_request or prepare(repo, folder, mode, module_time_limit_s,
                    selected=selected, gate_job=attempt.gate_job, source=gate_source.deployment_source(attempt_deployment),
                    type_dirs=type_dirs)
                if not saved_request:
                    # The new box does not run again what passed on a box that AWS ended.
                    keep_lost_passes(request, lost_boxes)
                if request['tree'] != identity['tree'] or request['head'] != identity['commit']:
                    raise GateRefused('The checkout changed between cloud attempts')
                if not accepts_suite_mode(repo, ledger.text(request, 'commit'), mode):
                    reservation.status = 0
                    return cloud_gate.CloudDeclined(old_candidate_reason(mode), 'run_ends')
                if cloud_gate.saved_gate_job(request) != attempt.gate_job:
                    request['gate_job'] = state['gate_job']
                request['mode'] = mode.value
                request['full'] = full
                if isinstance(command_job, StepJob) and command_job.step == 'test-modules' and not request.get('imports'):
                    request['named_modules'] = True
                    request['split'] = True
                    request['module_time_limit_s'] = values.whole('lifetime_minutes') * 60
                if deadline_part:
                    request.update(split=True, deadline_part=True)
                if retry_launch:
                    request['retry_launch'] = retry_launch
                if lost_boxes:
                    # The Builds page tooltip shows the run time on each machine; this is when the new one began.
                    _ = request.setdefault('box_started_at', time.time())
                if isinstance(dispatch, AssignedCloudGate):
                    dispatch.bind_request(request)
                if isinstance(attempt.daily_limit, OutsideDailyLimit):
                    request[OUTSIDE_DAILY_LIMIT] = attempt.daily_limit.words
                for key in (BOX_TYPE_PIN, REGION_PIN):
                    _ = request.pop(key, None)
                # Each attempt gets new placement facts, so a retry sees the latest interruptions and pauses.
                request[cloud_gate.GATE_PLACEMENT] = cloud_gate.controller_placement(
                    directory, attempt_deployment, mode.value, account, time.time()).payload()
                publish_first_counter(reservation.sidecar, request)
                cloud_gate.save(folder / 'request.json', request)
                cloud_gate.save(saved_deployment, attempt_deployment)
                if isinstance(dispatch, AssignedCloudGate):
                    dispatch.journal.register(dispatch.binding.claim, dispatch.holder, folder)
                submit = partial(run_gate_controller, unit=gate_unit(folder), folder=folder,
                                 stop_timeout=stop_timeout, service=service, dispatch=dispatch, resume_after_wait=True)
                outcome = run_service(repo, folder, request, command, submit, book, dispatch=dispatch)
                if isinstance(outcome, CloudCompleted):
                    reservation.status = int(not outcome.run.passed)
                    return outcome
                result = gate_availability.read(result_path) if result_path.exists() else {}
                failure = retryable_cloud_failure(result)
            reservation.status = 0
            launch_path = folder / 'launch.json'
            if failure is cloud_gate.RetryableCloudFailure.NONE:
                if (attempt.interruptions or box_failures) and (
                        not launch_path.exists() or not gate_availability.read(launch_path).get('instance')):
                    return CloudMachineFailure(outcome.reason, outcome.decline_kind)
                return outcome
            if folder != lost_send and not booking_terminated(folder, book):
                return CloudMachineFailure(outcome.reason)
            if not launch_path.is_file():
                return CloudMachineFailure(outcome.reason, 'aws_closed')
            if failure in (cloud_gate.RetryableCloudFailure.SPOT, cloud_gate.RetryableCloudFailure.LOST):
                if counted_interruption != folder.name:
                    attempt.interruptions += 1
                    counted_interruption = folder.name
                    lost_boxes.append(box := lost_box(repo, folder, aws_ended=failure is cloud_gate.RetryableCloudFailure.SPOT,
                                                     head=head, tree=tree))
                    if failure is cloud_gate.RetryableCloudFailure.SPOT:
                        print(f'AWS ended a box; its passes were kept: {len(ledger.rows(box, "kept"))} modules.', flush=True)
                    else:
                        box['missing_verdict'] = True
                        attempt.lost_verdict = True
                        print(f'AWS gate lost a box without a trusted verdict. {outcome.reason}', flush=True)
            else:
                last_box_failure = outcome.reason
                if counted_box_failure != folder.name:
                    box_failures += 1
                    counted_box_failure = folder.name
                    lost_boxes.append(lost_box(repo, folder, aws_ended=False, head=head, tree=tree))
            launch = gate_availability.read(launch_path)
            next_variant = ledger.instant(launch, 'variant') + 1
            retry_launch = {key: launch[key] for key in ('variants', 'spot_price_reads', 'dropped_offers') if key in launch}
            retry_launch['variant'] = next_variant
            cloud_gate.save(current, {**state, 'spot_interruptions': attempt.interruptions,
                           'counted_interruption': counted_interruption, 'retry_launch': retry_launch,
                           'box_failures': box_failures, 'counted_box_failure': counted_box_failure,
                           'last_box_failure': last_box_failure, cloud_gate.LOST_BOXES: lost_boxes})
            if attempt.interruptions > retry_limit:
                return CloudMachineFailure('The Spot interruption retry limit is reached', 'aws_closed')
            if box_failures > box_retry_limit:
                return CloudMachineFailure(f'The box failure retry limit is reached: {last_box_failure}', 'aws_closed')
            if next_variant >= len(ledger.rows(launch, 'variants')):
                if failure is cloud_gate.RetryableCloudFailure.BOX:
                    return CloudMachineFailure(f'Box failure: {last_box_failure}. {cloud_gate.NO_CLOUD_CAPACITY_CHOICE}')
                return CloudMachineFailure(cloud_gate.NO_CLOUD_CAPACITY_CHOICE)
            folder = root / uuid4().hex
            saved_request = {}
            attempt.identifier = folder.name
            attempt.gate_job = command_job
            attempt.outcome_path = None
            folder.mkdir()


def service_command(module: str, arguments: Sequence[str], unit: str) -> list[str]:
    """Build the GPU trial command with its configured timeout."""
    return cloud_gate.controller_service_command(module, arguments, unit, stop_timeout=cloud_gate.controller_stop_timeout(gate_availability.settings()))


def run_gate_controller(command: Sequence[str], unit: str, folder: Path, stop_timeout: float,
                        service: Callable[[Sequence[str]], int], *,
                        dispatch: AssignedCloudGate | cloud_gate.UnassignedCloudGate = cloud_gate.UNASSIGNED_CLOUD_GATE,
                        resume_after_wait: bool = False) -> int:
    """Submit the controller unit. With resume_after_wait, the gate waits in wait.sh and runs again at the end."""

    @contextmanager
    def registration() -> Generator[None]:
        if isinstance(dispatch, AssignedCloudGate):
            with dispatch.journal.lock(wait=False) as access:
                if access is LockResult.BUSY:
                    raise process_stop.GateControllerBusy('The AWS worker holds the dispatch lock')
                try:
                    _ = dispatch.journal.require_open(dispatch.binding.claim, dispatch.holder)
                except ledger.LedgerUnavailable as error:
                    raise process_stop.GateControllerBusy(str(error)) from error
                yield
        else:
            yield

    def start(controller: process_stop.GateController) -> int:
        registration = [f'--setenv={process_stop.GATE_CONTROLLER_ENV}={controller.record}',
                        f'--description={controller.description}']
        if '--paired-worker' in command:
            return service([*command[:2], *registration, *command[2:]])
        log = controller.log_path
        output = [f'--property=StandardOutput=append:{log}', f'--property=StandardError=append:{log}']
        launch = [*command[:2], *registration, *output, *(part for part in command[2:] if part != '--pipe')]
        if resume_after_wait and service is run_user_service and '--wait' in command:
            return wait_in_shell(controller, launch, dispatch)
        return service(launch)

    return process_stop.GateController.submit(unit, stop_timeout, folder, start, registration=registration())




# The resumed gate already has its AWS launch permission; the queue answers a second request with "consumed".
AUTHORIZED_ITEM_ENV = 'WAIT_AWS_AUTHORIZED_ITEM'


def wait_in_shell(controller: process_stop.GateController, command: Sequence[str],
                  dispatch: AssignedCloudGate | cloud_gate.UnassignedCloudGate) -> int:
    """Start the controller unit, then replace this gate with wait.sh until the unit ends.

    No python process stays alive during the wait. The pid and its start time stay the same, so the queue,
    the claim and the journal still name a live holder. The held lock descriptors stay open. At the end,
    wait.sh runs this gate command again, and run_cloud_request finishes the submission from its saved files.
    """
    log = controller.log_path
    launch = ['--no-block' if part == '--wait' else part for part in command]
    status = run_user_service(launch)
    if status:
        return status
    environment = {**os.environ, 'XDG_RUNTIME_DIR': process_stop.user_systemd_environment()['XDG_RUNTIME_DIR'],
                   waits.WAIT_RESUME_ENV: str(controller.record), file_lock.HELD_FDS_ENV: file_lock.held_fds_value(),
                   queue_place.HELD_GRANTS_ENV: queue_place.held_grants_value(), **caller_env.renew_prepared_gate_handoff()}
    if isinstance(dispatch, AssignedCloudGate):
        environment[AUTHORIZED_ITEM_ENV] = json.dumps(dispatch.item.payload())
    waits.exec_wait(['--interval', f'{waits.read(waits.WaitSize.FAST).seconds:g}', '--unit', controller.unit,
                     '--follow', str(log), '--on-stop', shlex.join(['systemctl', '--user', 'stop', controller.unit])],
                    [sys.executable, *sys.orig_argv[1:]], environment)


def finish_resumed_controller(folder: Path) -> None:
    """Finish the submission of folder when this gate is the resume of a wait in wait.sh."""
    record = os.environ.get(waits.WAIT_RESUME_ENV, '')
    if not record or Path(record).parent != folder.resolve():
        return
    end = os.environ.pop(waits.WAIT_END_ENV, '')
    del os.environ[waits.WAIT_RESUME_ENV]
    try:
        process_stop.GateController.resume(Path(record))
    except (process_stop.GateControllerRegistrationFailed, process_stop.GateControllerStopFailed) as error:
        print(str(error), file=sys.stderr, flush=True)
    status = waits.stop_status(end)
    if status is not None:
        raise SystemExit(status)


def saved_booking(book: ledger.CostLedger, attempt: str) -> ledger.GateReservation | None:
    """Read one booking, open or ended, without the other ended bookings."""
    return book.read_gate_booking(attempt) if book.path.exists() else None


def booking_terminated(folder: Path, book: ledger.CostLedger) -> bool:
    booking = saved_booking(book, folder.name)
    return booking is not None and isinstance(booking.state, ledger.GateTerminated)


def run_service(repo: Path, folder: Path, request: dict[str, object], command: Sequence[str],
                service: Callable[[Sequence[str]], int], book: ledger.CostLedger, *,
                dispatch: AssignedCloudGate | cloud_gate.UnassignedCloudGate = cloud_gate.UNASSIGNED_CLOUD_GATE) -> cloud_gate.CloudDeclined | CloudCompleted:
    launch = folder / 'launch.json'
    result = folder / 'outcome.json'
    archive = folder / gate_source.SOURCE_ARCHIVE
    private_source = request.get('source_form') == gate_source.SOURCE_FORM

    def discard_unstarted_archive() -> None:
        if not archive.is_file():
            return
        try:
            with exclusive(folder / 'controller.lock', wait=False) as access:
                if access is LockResult.BUSY or launch.exists():
                    return
                booking = saved_booking(book, folder.name)
                if booking is None or not ledger.gate_is_open(booking):
                    cloud_gate.discard_source_archive(folder)
        except (OSError, ledger.LedgerUnavailable) as error:
            print(f'Gate source archive cleanup failed. {error}', file=sys.stderr)

    # The service owns every AWS call. The session only reads local evidence.
    try:
        if private_source and not launch.exists() and not archive.is_file():
            gate_source.archive(repo, folder, gate_source.request_commits(request))
        _ = service(command)
    except process_stop.GateControllerOutsideRunSlice as error:
        raise GateRequestRefused(str(error)) from error
    except (process_stop.GateControllerRegistrationFailed, process_stop.GateControllerStopFailed) as error:
        print(str(error), file=sys.stderr, flush=True)
        if not isinstance(error, process_stop.GateControllerCleanupUnconfirmed):
            if not result.exists() or gate_availability.read(result).get('status') != 'complete':
                if booking_terminated(folder, book):
                    return retry_missing_verdict(folder, book, cloud_gate.NO_SCALER_RESULT)
                raise GateRefused(cloud_gate.NO_SCALER_RESULT) from None
    finally:
        if private_source:
            with cancellation.defer_cleanup_signals():
                discard_unstarted_archive()
    if not result.exists():
        if booking_terminated(folder, book):
            return retry_missing_verdict(folder, book, cloud_gate.NO_SCALER_RESULT)
        return cloud_gate.CloudDeclined(cloud_gate.NO_SCALER_RESULT)
    try:
        outcome = gate_availability.read(result)
    except (ValueError, KeyError, TypeError) as error:
        return retry_missing_verdict(folder, book, str(error))
    if outcome.get('status') == cloud_gate.SPLIT_REQUIRED:
        return read_split(folder, outcome)
    if outcome.get('status') == gate_dispatch.RUN_WORD_REFUSED:
        return cloud_gate.CloudDeclined(ledger.text(outcome, 'reason'), 'run_ends')
    if outcome.get('status') == gate_dispatch.AWS_CLOSED:
        return cloud_gate.CloudDeclined(ledger.text(outcome, 'reason'), 'aws_closed')
    if outcome.get('status') != 'complete':
        reason = ledger.text(outcome, 'reason')
        if retryable_cloud_failure(outcome) is not cloud_gate.RetryableCloudFailure.NONE:
            return CloudMachineFailure(reason)
        if booking_terminated(folder, book):
            return retry_missing_verdict(folder, book, reason)
        return cloud_gate.CloudDeclined(reason)
    try:
        row = outcome_result(folder, outcome)
    except (OSError, ValueError, KeyError, TypeError) as error:
        return retry_missing_verdict(folder, book, str(error))
    return _complete_outcome(repo, folder, request, row, book, dispatch=dispatch)


def _validated_completion(request: dict[str, object], row: dict[str, object]) -> tuple[
    gate.GateRun, dict[str, object] | None, str
]:
    cloud_gate.validate_result(row, request)
    guest_error = ledger.text(row, 'error') if row.get('verdict') == 'error' else ''
    record = None
    if guest_error:
        job = gate.GateJobResult('runner', 'aws-guest', 1, 0, guest_error, kind=gate.GateJobKind.RUNNER_FAILURE)
        run = gate.GateRun((*kept_jobs(request), job), 0, 0)
    else:
        selection = gate_box.completion_selection(ledger.text(request, 'mode'), split=request.get('split') is True)
        run, box_record = join_kept_passes(request, gate_box.decode_run(row['gate']), ledger.mapping(row['record']))
        record = {**box_record, 'selection': selection}
    return run, record, guest_error


def _import_completion(folder: Path, request: dict[str, object], row: dict[str, object],
                       run: gate.GateRun, record: dict[str, object] | None) -> None:
    if record is None:
        # The caller marks the whole split plan after a part ends the gate.
        if request.get('deadline_part') is not True:
            cloud_gate.save(folder / 'imported.json', {'id': 'gate-' + folder.name})
    else:
        import_record(folder, {**row, 'record': record, 'gate': gate_box.encode_run(run)})


def _complete_outcome(repo: Path, folder: Path, request: dict[str, object],
                      row: dict[str, object], book: ledger.CostLedger, *,
                      dispatch: AssignedCloudGate | cloud_gate.UnassignedCloudGate = cloud_gate.UNASSIGNED_CLOUD_GATE) -> cloud_gate.CloudDeclined | CloudCompleted:
    try:
        run, record, guest_error = _validated_completion(request, row)
        head = ledger.text(request, 'head')
        completed = CloudCompleted(run)
    except (OSError, ValueError, KeyError, TypeError) as error:
        return retry_missing_verdict(folder, book, str(error))
    if gate.checked_git(repo, 'rev-parse', 'HEAD') != head:
        return cloud_gate.CloudDeclined('The checkout changed during the cloud attempt')
    if isinstance(dispatch, AssignedCloudGate):
        if request.get('placement_claim') != dispatch.binding.claim.claim_id:
            return cloud_gate.CloudDeclined('The verdict names a different AWS claim')
    if record is not None and (request.get('deadline_part') is True or _unfinished_modules(run)):
        print((folder / 'gate.log').read_text(), end='', flush=True)
        return CloudPartCompleted(run, folder, record)
    if isinstance(dispatch, AssignedCloudGate):
        dispatch.outcome = completed
    _import_completion(folder, request, row, run, record)
    if record is None:
        print(f'AWS gate failed: {guest_error}', file=sys.stderr, flush=True)
    else:
        print((folder / 'gate.log').read_text(), end='', flush=True)
    return completed


def begin_assigned_gate(assignment: placement.PlacementAssignment) -> AssignedCloudGate:
    """Record the caller in the journal that the queue supplied."""
    start = process_start(os.getpid())
    if not isinstance(start, Started):
        raise gate.AwsGateTookNoRun('The AWS gate caller has no readable process identity')
    holder = placement.ClaimHolderIdentity(store.host_name(), os.getpid(), start.start)
    sidecar = os.environ.get('BUILDLOG_PLACEMENT_SIDECAR')
    if not sidecar:
        raise gate.AwsGateTookNoRun('The AWS gate placement has no sidecar')
    try:
        binding = gate_dispatch.GateDispatchBinding.read(gate_dispatch.gate_dispatch_binding_path(Path(sidecar)))
        if binding.claim != placement.assigned_claim_reference(assignment):
            raise ValueError('The AWS binding names a different claim')
        dispatch = AssignedCloudGate(binding, holder)
        dispatch.journal.begin(binding, holder)
        return dispatch
    except (OSError, ValueError) as error:
        raise gate.AwsGateTookNoRun(f'The AWS prelaunch record is unavailable. {error}') from error


def authorize_assigned_gate(assignment: placement.PlacementAssignment, dispatch: AssignedCloudGate) -> None:
    claim = dispatch.binding.claim
    authorized = os.environ.pop(AUTHORIZED_ITEM_ENV, None)
    if authorized is not None and os.environ.get(waits.WAIT_RESUME_ENV):
        payload = cast(dict[str, str], json.loads(authorized))
        source = payload['source']
        if source not in get_args(admission_records.ItemSource):
            raise gate.AwsGateTookNoRun(f'The resumed AWS gate has an invalid List item source: {source}')
        dispatch.item = admission_records.ItemRecord(payload['item'], cast(admission_records.ItemSource, source))
        return
    try:
        authorization = admission_client.consume_permission(
            wire.ConsumePermission(admission_client.request_id(), assignment, claim, dispatch.holder))
    except (OSError, wire.AdmissionUnavailable) as error:
        raise gate.AwsGateTookNoRun(f'The AWS launch permission is unavailable. {error}') from error
    if isinstance(authorization, wire.DispatchStatus):
        if isinstance(authorization.permission, placement.PermissionConsumed):
            raise gate.AwsGateLaunchPending(f'The AWS launch permission was consumed. {authorization.reason}')
        settled = dispatch.journal.settle(claim, dispatch.holder)
        if isinstance(settled, placement.DispatchPathPending):
            raise gate.AwsGateLaunchPending(settled.reason)
        raise gate.AwsGateTookNoRun(f'The queue refused AWS launch permission. {authorization.reason}')
    if (authorization.assignment, authorization.claim) != (assignment, claim):
        raise gate.AwsGateTookNoRun('The AWS launch permission differs from the request')
    dispatch.item = authorization.item or admission_records.MISSING_ITEM


def alert_unknown_verdict(dispatch: AssignedCloudGate) -> None:
    claim = dispatch.binding.claim.claim_id
    cloud_gate.alert_gate_fault(f'aws-gate-unknown-{claim}', f'AWS gate claim {claim} ended without a classified verdict.')


def route(repo: Path, *, mode: gate.SuiteMode, full: bool, module_time_limit_s: float,
                   assignment: placement.PlacementAssignment, selected: gate.AllModules | gate.TreeSelection = gate.ALL_MODULES,
                   gate_job: StepJob | GateJobNotRecorded = GATE_JOB_NOT_RECORDED,
                   type_dirs: Sequence[str] = (), daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT) -> gate.GateRun:
    """Use the assignment once and report its verdict or its lack of a verdict."""
    dispatch = begin_assigned_gate(assignment)
    settlement = None
    with gate.unwind_aws_gate_on_interrupt(), ExitStack() as settlement_signals:
        report = True
        try:
            try:
                authorize_assigned_gate(assignment, dispatch)
            except gate.AwsGateLaunchPending:
                report = False
                alert_unknown_verdict(dispatch)
                raise
            except gate.AwsGateTookNoRun:
                report = False
                raise
            outcome = run(repo, mode=mode, full=full, module_time_limit_s=module_time_limit_s,
                          selected=selected, gate_job=gate_job, dispatch=dispatch, type_dirs=type_dirs,
                          daily_limit=daily_limit)
            # Enter the mask inside the try so a signal during entry still reports.
            settlement_signals.enter_context(cancellation.defer_cleanup_signals())
            if not isinstance(dispatch.outcome, CloudCompleted):
                dispatch.outcome = outcome
        finally:
            if report:
                settlement = report_assigned_gate(assignment, dispatch)
                # A settled dispatch releases its request file also when the run raised (List 2718).
                if not isinstance(settlement, placement.DispatchPathPending):
                    release_aws_gate_request(dispatch)
    assert settlement is not None
    outcome = dispatch.outcome
    if isinstance(outcome, cloud_gate.CloudDeclined) and outcome.decline_kind == 'run_ends':
        raise GateRequestRefused(outcome.reason)
    if isinstance(outcome, CloudMachineFailure) and settlement != 'no launch':
        raise AwsGateUnavailable(f'The AWS gate could not complete. {outcome.reason}')
    if isinstance(settlement, placement.DispatchPathPending):
        if isinstance(outcome, CloudCompleted):
            reason = ' '.join(settlement.reason.split())
            print(f'AWS gate settlement remains open. {reason}', file=sys.stderr, flush=True)
            return outcome.run
        alert_unknown_verdict(dispatch)
        raise gate.AwsGateLaunchPending(f'{settlement.reason}. {outcome.reason}')
    if isinstance(outcome, CloudCompleted):
        return outcome.run
    if settlement == 'no launch':
        raise gate.AwsGateTookNoRun(f'AWS gate took no run. {outcome.reason}')
    alert_unknown_verdict(dispatch)
    raise gate.AwsGateLaunchPending(f'The AWS gate result is unknown. {outcome.reason}')


@cancellation.defer_cleanup_signals()
def report_assigned_gate(assignment: placement.PlacementAssignment, dispatch: AssignedCloudGate
                         ) -> gate_dispatch.GateDispatchSettlement | placement.DispatchPathPending:
    claim = dispatch.binding.claim
    outcome = dispatch.outcome
    settled = dispatch.journal.settle(claim, dispatch.holder)
    path = settled if isinstance(settled, placement.DispatchPathPending) else placement.DispatchPathSettled()
    evidence = (execution_identity.ExecutionNotStarted() if settled == 'no launch'
                else execution_identity.ExecutionEvidenceUnavailable('AWS gate dispatch', time.time()))
    run_ends = isinstance(outcome, cloud_gate.CloudDeclined) and outcome.decline_kind == 'run_ends'
    if isinstance(outcome, CloudCompleted):
        disposition = placement.AttemptCompleted(int(not outcome.run.passed))
    elif run_ends:
        disposition = placement.AttemptCancelled(outcome.reason)
    elif settled == 'no launch':
        kind = outcome.decline_kind if isinstance(outcome, cloud_gate.CloudDeclined) else 'temporary'
        disposition = placement.PrelaunchRefused(f'AWS gate took no run. {outcome.reason}', kind)
    elif isinstance(outcome, CloudMachineFailure):
        disposition = placement.AWS_GATE_MACHINE_FAILURE
    elif isinstance(settled, placement.DispatchPathPending):
        disposition = placement.AttemptDeclined(outcome.reason)
    else:
        disposition = placement.AttemptCancelled(outcome.reason)
    try:
        _ = admission_client.report_execution(wire.ExecutionReport(
            admission_client.request_id(), assignment, claim, evidence, disposition, path,
            aws_run_word_refused=run_ends))
    except (OSError, wire.AdmissionUnavailable) as error:
        print(f'Cannot report the AWS gate result to the queue. {error}', file=sys.stderr, flush=True)
    return settled


def import_saved(folder: Path, *, dry_run: bool) -> None:
    if _outcome_imported(folder):
        print(f'skipped {folder.name} already imported')
        return
    outcome = gate_availability.read(folder / 'outcome.json')
    if outcome.get('status') != 'complete':
        raise ValueError(f"outcome is not complete ({outcome.get('status')})")
    request = gate_availability.read(folder / 'request.json')
    if ledger.text(request, 'attempt') != folder.name:
        raise ValueError('The request names a different attempt')
    if request.get('deadline_part'):
        raise ValueError('The request is a deadline part')
    # Named modules and import checks also use split=True for a subset.
    if ('parts' in outcome or 'parts' in request or request.get('split_plan') or (folder / 'split-plan.json').exists()
            or request.get('split') and not (request.get('named_modules') or request.get('imports'))):
        raise ValueError('The request is a split plan')
    _ = ledger.text(request, 'head')
    row = outcome_result(folder, outcome)
    run, record, _ = _validated_completion(request, row)
    if dry_run:
        mode = ledger.text(request, 'mode')
        verdict = ledger.text(row, 'verdict')
        commit = ledger.text(request, 'commit')[:12]
        print(f'would import {folder.name} {mode} {verdict} {commit}')
        return
    _import_completion(folder, request, row, run, record)
    print(f'imported {folder.name}')


def main(arguments: Sequence[str] | None = None) -> int:
    """Check a saved AWS gate request or import completed attempts."""
    parser = argparse.ArgumentParser(description=main.__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    _ = modes.add_argument('--check-request', nargs=2, metavar=('JOURNAL', 'CLAIM_ID'))
    _ = modes.add_argument('--import-saved', action='store_true')
    _ = parser.add_argument('--dry-run', action='store_true')
    _ = parser.add_argument('folders', type=Path, nargs='*', metavar='FOLDER')
    _ = parser.add_argument('--result-file', type=Path,
                            help='the saved result to read when the journal is gone')
    args = parser.parse_args(arguments)
    result_file = cast(Path | None, args.result_file)
    folders = cast(list[Path], args.folders)
    dry_run = cast(bool, args.dry_run)
    if cast(bool, args.import_saved):
        if not folders or result_file is not None:
            parser.error('--import-saved requires folders and does not accept --result-file')
        status = 0
        for folder in folders:
            try:
                import_saved(folder, dry_run=dry_run)
            except (OSError, ValueError, KeyError, TypeError, OverflowError) as error:
                print(f"skipped {folder.name} {' '.join(str(error).splitlines())}", file=sys.stderr)
                status = 1
        return status
    if folders or dry_run:
        parser.error('Folders and --dry-run require --import-saved')
    journal, claim_id = cast(list[str], args.check_request)
    try:
        _, _, outcome = check_aws_gate_request(
            AwsGateRequestWait(claim_id, Path(journal), result_file))
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    print('result ready' if isinstance(outcome, SavedAwsGateResult) else outcome)
    return 0


if __name__ == '__main__':
    sys.exit(main())

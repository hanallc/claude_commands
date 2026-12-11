"""Run the gate, or one argv of a hand made run, in the Mac's Linux guest.

Wait for proof that the guest run ended.
If the wait expires, fail the route. The guest keeps its run lock until the run ends.
If the gate parent and module supervisor die, a descendant can keep the lock and prevent proof.
Without a signal handler, Python can raise KeyboardInterrupt at any bytecode. An interrupt outside the protected block acts like process death.
When this process ends by any signal, the link to the guest ends, and the guest ends the run. The guest timeout still ends the run.
"""
from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import AbstractContextManager, ExitStack, contextmanager, redirect_stdout, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
import errno
import fcntl
from functools import partial
import hashlib
from importlib import import_module
from io import BytesIO, TextIOBase
import json
import math
from pathlib import Path
import os
import re
from select import PIPE_BUF
from selectors import DefaultSelector, EVENT_READ, EVENT_WRITE
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from time import monotonic, sleep, time
from typing import TYPE_CHECKING, Literal, NotRequired, TextIO, TypedDict, cast, final, override
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid4, uuid5

from scripts.build_queue import admission_records, execution_identity
from scripts.build_queue.admission_jobs import GateJobNotRecorded, StepJob
from scripts.build_targets import target_config
from scripts.build_targets.gate_targets import (
    SSH_CONNECT_TIMEOUT_SECONDS as SSH_CONNECT_TIMEOUT_SECONDS, SSH_OPTIONS as SSH_OPTIONS,
)
from scripts.buildlog import machine_facts, sample as machine_sample, store
from scripts.lib import atomic_file, build_copies, build_folders, cancellation, conf, conf_reads, git_exclude, process_group, process_start
from scripts.lib.process_stat import PROC_ROOT
from scripts.mac_test import claim_state, eligibility
from scripts.mac_test.claim_state import (
    FULL_BUNDLE_RETRY_SUFFIX as FULL_BUNDLE_RETRY_SUFFIX,
    PLACED_GUEST_ATTEMPT_PREFIX,
    placed_guest_attempt as _placed_guest_attempt,
)
from scripts.production.gate_modules import GateRefused, discover_test_modules
from scripts.production.gate_routes import (
    AllModules, GateJobKind, GateResultUnknown, GateRun, GateStoppedOnRed, GuestGateBlocked, ModuleCoverage, NoGateRecord,
    RecordSelection, SuiteMode, TreeSelection,
)
from scripts.test_times import gate_record
from scripts.test_times.gate_record import TYPE_CHECK_JOB

if TYPE_CHECKING:
    from scripts.aws_target.cloud_gate import ModuleProgress
    from scripts.build_queue.admission_protocol import DispatchStatus, ExecutionReport, Reply
    from scripts.build_queue.admission_wire import PlacementStatusRequest
    from scripts.build_queue.placement import AttemptCompleted, NoTerminalReport, Pending, PlacementAssignment, ProviderClaimReference, Settled


TARGET = eligibility.MAC_LINUX_TARGET
GUEST_CLAIM_TARGET = eligibility.MAC_LINUX_CLAIM_TARGET
ORIGIN_MAIN = 'refs/remotes/origin/main'
RUNNER_PATH = 'scripts/build_targets/mac_linux.py'
BOOTSTRAP_DIR = '.git/mac-linux'
# Give the guest port forward time to accept a new connection.
CONNECT_RETRY_SECONDS = 1
INNER_CONNECT_READY = 'mac-linux inner SSH ready'
INNER_CONNECT_MARKER = 'mac-linux inner SSH connect failed'
INNER_CONNECT_STATUS = 254
GUEST_ACCEPTED = 'mac-linux command accepted'
INNER_CONNECT_ERROR = re.compile(
    r'ssh: connect to host [^\s]+ port [0-9]+: Connection (?:reset by peer|refused)\r?\n?')
SSH_CONNECT_ERROR = re.compile(
    r'^ssh: (?:connect to host \S+ port [0-9]+: |Could not resolve hostname )'
    + r'|^(?:Connection timed out during banner exchange'
    + r'|(?:banner exchange: Connection to \S+ port [0-9]+: |kex_exchange_identification: (?:(?:read|write): )?)'
    + r'(?:Broken pipe|Operation timed out|Connection (?:closed by remote host|reset by peer|timed out)))\r?$',
    re.MULTILINE,
)
# Allow time for setup, cleanup, and result transfer.
TRANSFER_ALLOWANCE_SECONDS = 120
GUEST_REF_TIMEOUT_SECONDS = 30
GUEST_KILL_GRACE_SECONDS = 3
GUEST_CLEANUP_TIMEOUT_SECONDS = 25
MISSING_PREREQUISITE_STATUS = 75
MISSING_PREREQUISITE_MESSAGE = 'Repository lacks these prerequisite commits:'
GUEST_END_PENDING_STATUS = 76
_GUEST_ANSWER = 'mac-linux guest shell answered'
_GUEST_RUN_LOCK_HELD = 'The guest run lock is still held.'
GUEST_CHECKOUT_MACHINE_CHANGED = 'A different guest answered the SSH request.'
GUEST_MACHINE_CHANGED = 'A different guest answered the SSH request. The machine ID differs from the armed guest.'
RUN_LOCK_PATH = '.git/mac-linux-run.lock'
RUN_LOCK_FD = 9
# The runner takes this word and the reply descriptor to run the gate in the leased folder.
RUN_COPY = '--run-copy'
GUEST_FOLDER_LOCK_ENV = 'MAC_LINUX_BUILD_FOLDER_FD'
GUEST_FOLDER_RECORD_PREFIX = 'mac-linux-folder'
ARM_RECORD_PREFIX = 'mac-linux-armed'
# The guest prints this line, with the attempt, before it starts the argv of a command request.
RUN_START = 'mac-linux run start'
GUEST_PROGRESS = 'mac-linux progress '
GUEST_MEMORY = 'mac-linux memory '
GUEST_REPORT = 'mac-linux report '
# natedev prints each guest module record with this prefix when it arrives, so a long guest run shows its progress.
GUEST_LOG_PREFIX = 'mac-linux: '
# The guest prints this line, with the attempt, to stderr when it has taken the run lock.
RUN_LOCKED = 'mac-linux run locked'
# The guest prints this line, with the attempt, when it refuses a command word; it starts nothing after it.
RUN_REFUSED = 'mac-linux run refused'
# The guest stream exits with this status when the guest took no run lock, so the guest started nothing.
GUEST_NOT_LOCKED_STATUS = 77
# Folders of installed tools, on natedev and on the guest. A program found in one of them is a tool, not a program
# file that the hand made check reads. They are here because the guest runner can read only this module.
TOOL_FOLDERS = (Path('/nix/store'), Path('/usr'), Path('/bin'), Path('/sbin'))
# The first bytes of a compiled program file.
COMPILED_START = b'\x7fELF'
# The read limit of a hand made run, on natedev and on the guest, is here for the same reason;
# scripts/production/hand_made_limit.py adds the natedev paths.
# The folders of the system that the run reads: the tool folders, the system profile and /etc. /bin and /usr hold
# the /bin/sh and /usr/bin/env links. A missing folder is not bound.
SYSTEM_FOLDERS = (*TOOL_FOLDERS, Path('/run/current-system'), Path('/etc'))
# The system folders in which a user can own an entry; the run does not see such an entry.
OWNED_FOLDERS = (Path('/etc'), Path('/bin'), Path('/usr'), Path('/sbin'))
# No one can change a file here, so a read only bind can have a link into it.
STORE = Path('/nix/store')
# The run sees its attempt temp folder at this path, and TMPDIR names it.
TEMP = Path('/tmp')
# The lock files of the cargo registry and git folders, at the top of CARGO_HOME.
CARGO_LOCKS = ('.package-cache', '.package-cache-mutate', '.global-cache')
# The key of the bwrap status line that gives the exit status of the program.
EXIT_STATUS = re.compile(rb'"exit-code"\s*:')
# The guest starts the argv with this shell in the limit: it prints the start line ($0), then runs the argv. So a
# limit that bwrap does not set up prints no start line.
START_SHELL = 'printf "%s\\n" "$0" && exec "$@"'
BWRAP_MISSING = 'bwrap is not on PATH, so the run cannot start under the read limit; the program did not start'
BWRAP_FAILED = ('bwrap did not start the program under the read limit (status {status}); the program did not start, '
                + 'and the output above gives the cause')
# The tree entry modes of a regular file.
FILE_MODES = ('100644', '100755')
CANCEL_RECORD_PREFIX = 'mac-linux-cancel'


class GuestUnavailable(RuntimeError):
    """The guest cannot return a completed gate."""


class GuestProbeBackoff(GuestUnavailable):
    """Backoff stopped the probe before SSH."""


class GuestArmNotSent(GuestUnavailable):
    """The guest received no arm command."""


class GuestNotLocked(GuestUnavailable):
    """The guest took no run lock, so it started nothing and has no end to prove."""


class GuestRefusedCommand(GuestUnavailable):
    """The guest refused a command word before the start, so it started nothing."""


class GuestMissingPrerequisite(GuestUnavailable):
    """The guest needs the full Git bundle."""


class GuestRepositoryRefused(GuestUnavailable):
    """The source repository cannot use the Mac Linux route."""

    def __init__(self, repository: str) -> None:
        self.repository: str = repository
        super().__init__(f'the Mac Linux guest accepts claude_commands, but the source repository is {repository}')


@dataclass(frozen=True)
class GuestCheckoutIdentity:
    """The guest machine and its physical checkout path."""

    machine_id: str
    checkout: str


@dataclass(frozen=True)
class GuestCheckoutUnrecorded:
    """The call has no saved guest checkout identity."""


@dataclass(frozen=True)
class GuestSshIdentity:
    ssh_hops: tuple[str, str]
    account: str


@dataclass(frozen=True)
class ManagedGuestProcess:
    """The PID and start time of the managed QEMU process."""

    identity: str
    started_at: float = field(default=0, compare=False)

    @classmethod
    def read(cls, value: object) -> ManagedGuestProcess | None:
        if not isinstance(value, str) or not re.fullmatch(
                r'[1-9][0-9]* [A-Z][a-z]{2} [A-Z][a-z]{2} [1-9][0-9]? [0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}', value):
            return None
        # The Mac uses the C locale for ps. Use the same names in any local locale.
        _, weekday, month, day, clock, year = value.split(' ')
        months = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
        try:
            month_number = months.index(month) + 1
            start = datetime.fromisoformat(f'{year}-{month_number:02d}-{int(day):02d}T{clock}')
        except ValueError:
            return None
        if weekday != ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')[start.weekday()]:
            return None
        return cls(value, start.replace(tzinfo=UTC).timestamp())


@dataclass(frozen=True)
class ManagedGuest:
    mac_hardware_uuid: str
    process: ManagedGuestProcess


@dataclass(frozen=True)
class GuestRetirementEvidenceUnavailable:
    """The launch record cannot identify the original Mac and process."""

    reason: str


MISSING_MAC_IDENTITY = GuestRetirementEvidenceUnavailable(
    'the launch record has no valid saved Mac identity (hardware UUID)')
MISSING_QEMU_IDENTITY = GuestRetirementEvidenceUnavailable(
    'the launch record has no valid saved QEMU process identity')


@dataclass(frozen=True)
class LegacyMacIdentityKnown:
    hardware_uuid: str


@dataclass(frozen=True)
class LegacyMacIdentityUnknown:
    """The journal does not identify one Mac for this route."""


@dataclass(frozen=True)
class LegacyGuestRetirement:
    """The arm row predates the journal's QEMU identity."""

    mac_identity: LegacyMacIdentityKnown | LegacyMacIdentityUnknown

    @property
    def missing_identity(self) -> GuestRetirementEvidenceUnavailable:
        return MISSING_MAC_IDENTITY if isinstance(self.mac_identity, LegacyMacIdentityUnknown) else MISSING_QEMU_IDENTITY


@dataclass(frozen=True)
class GuestSettings:
    ssh_hops: tuple[str, str]
    guest_user: str
    jobs: int
    run_time_limit_seconds: int
    unreachable_wait_seconds: int
    connect_attempt_limit: int
    checkout_identity: GuestCheckoutIdentity | GuestCheckoutUnrecorded = GuestCheckoutUnrecorded()
    managed_guest: ManagedGuest | None = None

    @property
    def guest_timeout_seconds(self) -> int:
        return self.run_time_limit_seconds + TRANSFER_ALLOWANCE_SECONDS

    @property
    def transfer_timeout_seconds(self) -> int:
        return self.guest_timeout_seconds + TRANSFER_ALLOWANCE_SECONDS

    def command(self, shell: str, *, diagnose_connect: bool = True, budget_inner_connect: bool = False,
                connect_timeout: int = SSH_CONNECT_TIMEOUT_SECONDS, pin_managed_process: bool = False) -> tuple[str, ...]:
        mac, guest = self.ssh_hops
        options = (*SSH_OPTIONS, *eligibility.server_alive_options(self.unreachable_wait_seconds))
        fixed_timeout = f'ConnectTimeout={connect_timeout}'
        inner_timeout = '"ConnectTimeout=$guest_connect_timeout"' if budget_inner_connect else fixed_timeout
        managed = self.managed_guest if pin_managed_process else None
        guest_command = shlex.join((*options, *(MANAGED_GUEST_SSH_OPTIONS if managed is not None else ()),
                                    '-l', self.guest_user, guest, shlex.join(('bash', '-c', shell))))
        guest_arguments = f'-o {inner_timeout} {guest_command}'
        inner = f'ssh {guest_arguments}'
        if diagnose_connect:
            # Only the SSH client writes this log. The shell reserves one status for a verified connect failure.
            inner = f'''log=$(mktemp "${{TMPDIR:-/tmp}}/mac-linux-ssh.XXXXXXXXXX") || exit 1
trap 'rm -f -- "$log"' EXIT
LC_ALL=C ssh -E "$log" {guest_arguments}
guest_ssh_status=$?
if [ "$guest_ssh_status" -eq 255 ] && LC_ALL=C awk '
    {{ sub(/\\r$/, "") }}
    NR == 1 && /^ssh: connect to host [^[:space:]]+ port [0-9]+: Connection (reset by peer|refused)$/ {{ found = 1 }}
    END {{ exit !(NR == 1 && found) }}
' "$log"; then
    printf '%s\\n' {shlex.quote(INNER_CONNECT_MARKER)} >&2
    guest_ssh_status={INNER_CONNECT_STATUS}
elif [ "$guest_ssh_status" -eq {INNER_CONNECT_STATUS} ]; then
    printf '%s\\n' 'The guest SSH command exited {INNER_CONNECT_STATUS}.' >&2
    guest_ssh_status=255
fi
cat "$log" >&2
exit "$guest_ssh_status"'''
        if budget_inner_connect:
            inner = f'''printf '%s\\n' {shlex.quote(INNER_CONNECT_READY)}
IFS= read -r guest_connect_timeout || exit 1
case "$guest_connect_timeout" in
    ""|0*|*[!0-9]*) exit 1 ;;
esac
{inner}'''
        if managed is not None:
            # Bind the arm reply to the process saved before the queue granted permission.
            inner = managed_guest_arm(inner, managed)
        return ('ssh', '-o', fixed_timeout, *options, mac, inner)


def read_ssh_identity(settings: conf.ConfigRead) -> GuestSshIdentity:
    hops = settings.value('ssh.hops', str.split, recover_invalid=False)
    user = settings.text('guest.user', recover_invalid=False)
    if len(hops) != 2 or not all(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', host) for host in hops):
        raise GuestUnavailable('ssh.hops must name two SSH aliases')
    if not re.fullmatch(r'[a-z_][a-z0-9_-]*', user):
        raise GuestUnavailable('guest.user must name a Linux user')
    return GuestSshIdentity((hops[0], hops[1]), user)


def read_settings(registry: conf.ConfigRead) -> GuestSettings:
    settings = conf.read(eligibility.mac_linux_target(registry).settings)
    identity = read_ssh_identity(settings)
    jobs = settings.value('test.jobs', int, recover_invalid=False)
    limit = settings.value('run.time_limit_seconds', int, recover_invalid=False)
    proof_wait = target_config.unreachable_wait_seconds(registry)
    connect_attempt_limit = settings.whole('ssh.connect_attempts')
    if jobs < 1 or limit < 1:
        raise GuestUnavailable('test.jobs and run.time_limit_seconds must be positive')
    return GuestSettings(identity.ssh_hops, identity.account, jobs, limit, proof_wait, connect_attempt_limit)


def mac_linux_reservation(repo: Path, work: SuiteMode | StepJob,
                          gate_job: StepJob | GateJobNotRecorded) -> AbstractContextManager[claim_state.ClaimIdentity]:
    """Take the Mac repository claim for the guest route."""
    from scripts.build_queue import mac_run

    return mac_run.held(repo, GUEST_CLAIM_TARGET, work, gate_job, keep_claim_on_error=_retain_guest_claim)


def _retain_guest_claim(error: BaseException) -> bool:
    return isinstance(error, (GuestOutage, GuestEndSaveFailed))


def save_lost_guest_fence(claim: claim_state.ClaimIdentity, record_guest_end: claim_state.GuestEndRecordWrite) -> bool:
    """Protect the exact claim until the guest end record is durable."""
    pid = os.getpid()
    start = process_start.process_start(pid)
    return isinstance(start, process_start.Started) and claim_state.save_lost_mac_fence(
        claim_state.state_paths(GUEST_CLAIM_TARGET), claim, claim_state.ClaimProcessOwner(pid, start.start),
        record_guest_end=record_guest_end)


def consume_launch_permission(launch: GuestLaunchRecovery, dispatch: GuestGateDispatch) -> None:
    """Consume permission after the gate syncs its launch record.

    The gate process is the holder, so the queue keeps the guest assignment current until the gate ends.
    If the reply is lost, the gate stops before it sends the arm command.
    """
    from scripts.build_queue import admission_client, admission_protocol as wire, placement

    gate_holder, = launch.holders
    assignment, reference = dispatch.assignment, dispatch.claim
    holder = placement.ClaimHolderIdentity(store.host_name(), gate_holder.pid, gate_holder.start)
    try:
        permission = admission_client.consume_permission(
            wire.ConsumePermission(admission_client.request_id(), assignment, reference, holder, guest_proof_required=True))
    except wire.AdmissionUnavailable as error:
        raise GuestPermissionUnknown(f'the launch permission is unavailable: {error}', reference) from error
    if isinstance(permission, wire.DispatchStatus):
        reason = f'the queue refused the launch permission: {permission.reason}'
        if isinstance(permission.permission, placement.PermissionConsumed):
            raise GuestPermissionUnknown(reason, reference)
        raise GuestTookNoRun(reason)
    if (permission.assignment, permission.claim) != (assignment, reference):
        raise GuestPermissionUnknown('the launch permission differs from the request', reference)
    dispatch.item = permission.item or admission_records.MISSING_ITEM


class MacLoadReading(TypedDict):
    state: Literal['read']
    load: float
    cpus: int
    written: float


class MacLoadAbsent(TypedDict):
    state: Literal['absent']
    reason: str


@dataclass(frozen=True)
class GuestGateSample:
    at: float
    mac_load: MacLoadReading | MacLoadAbsent


@dataclass(frozen=True)
class GuestGateSamples:
    start: GuestGateSample
    end: GuestGateSample


@dataclass(frozen=True)
class GuestGateSamplesUnavailable:
    """The controller did not observe both ends of the guest stream."""


@dataclass
class GuestGateDispatch:
    """The guest gate holds the queue's launch permission for this claim."""

    assignment: PlacementAssignment
    claim: ProviderClaimReference
    started: ArmedGuestAttempt | None = None
    settled: bool = False
    arm_requested: bool = False
    start_folder_payload: bytes = b''
    folder_start_reports: ExitStack = field(default_factory=ExitStack, repr=False, compare=False)
    samples: GuestGateSamples | GuestGateSamplesUnavailable = GuestGateSamplesUnavailable()
    end_unproven: GuestEndUnproven | None = None
    module_progress: ModuleProgress | None = None
    item: admission_records.ItemRecord = admission_records.MISSING_ITEM


class GuestRunRequest(TypedDict):
    """The fields of each guest request: the attempt, the commit and the unit that owns the lease."""
    attempt: str
    commit: str
    tree: str
    origin_main: str
    runner_commit: str
    unit: str


@final
class GuestRequest(GuestRunRequest):
    """Run the gate suites in the leased folder. Send one JSON result line."""
    mode: str
    full: bool
    selection: list[str] | Literal['all']
    named_modules: NotRequired[bool]
    module_passes: NotRequired[list[gate_record.ReusedModuleRow]]
    type_dirs: list[str]
    # natedev's basedpyright as a pip requirement; the guest installs it, as the AWS box does.
    type_checker: str
    module_time_limit_s: float
    run_time_limit_seconds: int
    jobs: int
    item: NotRequired[admission_records.ItemPayload]


@final
class GuestCommandRequest(GuestRunRequest):
    """Run one argv in the leased folder. Return the output and status of the guest run.

    checked holds the path in the checkout of each file that natedev read for a word of the argv.
    """
    work: str
    argv: list[str]
    checked: list[str]


def route_errors() -> tuple[type[Exception], ...]:
    """The errors that end a guest route with a reason."""
    from scripts.production import affected_modules

    return (GuestUnavailable, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError,
            GateRefused, affected_modules.GraphError)


def new_run_settings() -> GuestSettings | GuestNotStarted | str:
    """The guest settings for a new run. A guest that is off gives the reason, and a guest in retry backoff
    gives GuestNotStarted."""
    registry = conf.read('build_targets')
    try:
        # Gate start requires the live switch, as gate discovery does.
        if not target_config.target_enabled(registry, TARGET, missing=conf.UseConfiguredValue.CURRENT):
            return f'{TARGET} is off (build_targets.conf enabled.{TARGET}=off)'
        if isinstance(target_config.lane_limit(registry, TARGET, 'claude_commands'), target_config.ClosedLane):
            return f'{TARGET} has no open lane (build_targets.conf lanes.{TARGET}.claude_commands)'
    except conf.Unusable as error:
        return str(error)
    settings = read_settings(registry)
    if isinstance(eligibility.read_backoff(time(), TARGET), eligibility.ActiveBackoff):
        return GuestNotStarted('guest unreachable during retry backoff')
    return settings


@dataclass(frozen=True)
class CheckoutSource:
    """One commit of the checkout with its dirty files, and the origin/main that the guest main gets."""
    head: str
    commit: str
    tree: str
    origin_main: str
    origin_url: str
    runner_commit: str

    def bundle_tips(self) -> dict[str, str]:
        return {'candidate': self.commit, 'main': self.origin_main, 'runner': self.runner_commit}


@dataclass(frozen=True)
class CandidateSource(CheckoutSource):
    modules: frozenset[str]
    coverage: ModuleCoverage


def check_repository(repo: Path) -> None:
    """Refuse a checkout of a repository other than claude; the guest holds only the claude checkout."""
    repository = build_folders.repo_word(repo)
    if repository != 'claude':
        raise GuestRepositoryRefused(repository)


def runner_commit(repo: Path) -> str:
    """Find the clean runner commit and make its objects available to the bundle."""
    from scripts.production.gate import checked_git, git

    runner_folder = Path(__file__).resolve().parent
    try:
        top, _, commit = checked_git(runner_folder, 'rev-parse', '--show-toplevel', 'HEAD').rpartition('\n')
        root = Path(top)
        entries = checked_git(root, 'ls-files', '-v', '-z', '--cached', '--others', '--exclude-standard', '--', 'scripts/')
        tags = {entry[0] for entry in entries.split('\0') if entry}
        if any(tag == 'S' or tag.islower() for tag in tags):
            raise GuestTookNoRun(f'the guest runner scripts have assume-unchanged or skip-worktree flags in {root}')
        if ('?' in tags
                or checked_git(root, 'diff', '--cached', '--name-only', commit, '--', 'scripts/')
                or checked_git(root, 'diff', '--name-only', '--', 'scripts/')):
            raise GuestTookNoRun(f'the guest runner scripts have uncommitted changes in {root}')
        if git(repo, 'cat-file', '-e', f'{commit}^{{commit}}').returncode:
            _ = checked_git(repo, 'fetch', '--no-tags', '--no-write-fetch-head', str(root), commit)
    except (GateRefused, OSError, subprocess.SubprocessError) as error:
        raise GuestTookNoRun(f'cannot prepare the guest runner commit: {error}') from error
    return commit


def checkout_source(repo: Path) -> CheckoutSource:
    from scripts.aws_target import cloud_gate
    from scripts.production.gate import checked_git

    check_repository(repo)
    runner = runner_commit(repo)
    head = checked_git(repo, 'rev-parse', 'HEAD')
    origin_main = checked_git(repo, 'rev-parse', '--verify', f'{ORIGIN_MAIN}^{{commit}}')
    tree, dirty = cloud_gate.working_tree(repo)
    origin_url = checked_git(repo, 'remote', 'get-url', 'origin')
    origin = urlsplit(origin_url)
    if origin.password or origin.query or ('://' in origin_url and origin.username):
        raise GuestUnavailable('the origin URL must contain no credential')
    commit = checked_git(repo, 'commit-tree', tree, '-p', head, '-m', 'Mac Linux gate snapshot') if dirty else head
    return CheckoutSource(head, commit, tree, origin_main, origin_url, runner)


def blob_id(data: bytes, object_id_length: int) -> str:
    """The Git blob id of the bytes, for the object format of an id of that length."""
    digest = hashlib.sha256() if object_id_length == 64 else hashlib.sha1(usedforsecurity=False)
    digest.update(b'blob %d\0' % len(data) + data)
    return digest.hexdigest()


def tree_mismatches(repo: Path, tree: str, files: Mapping[str, bytes]) -> list[str]:
    """Each checked file, by its path in the checkout, that the tree lacks as a regular file with the checked bytes."""
    from scripts.production.gate import checked_git

    if not files:
        return []
    entries: dict[str, tuple[str, str]] = {}
    for entry in checked_git(repo, '--literal-pathspecs', 'ls-tree', '-z', tree, '--', *files).split('\0'):
        if entry:
            fields, name = entry.split('\t', 1)
            mode, _, blob = fields.split()
            entries[name] = (mode, blob)
    return [name for name, data in files.items()
            if (entry := entries.get(name)) is None or entry[0] not in FILE_MODES
            or entry[1] != blob_id(data, len(tree))]


def run_start_line(attempt: str) -> str:
    return f'{RUN_START} {attempt}'


def guest_start_line(attempt: str, folder: Path, home: Path) -> str:
    return f'{run_start_line(attempt)} {json.dumps({"folder": str(folder), "home": str(home)})}'


def run_locked_line(attempt: str) -> str:
    return f'{RUN_LOCKED} {attempt}'


def run_refused_line(attempt: str) -> str:
    return f'{RUN_REFUSED} {attempt}'


def candidate_source(repo: Path, selected: AllModules | TreeSelection) -> CandidateSource:
    source = checkout_source(repo)
    paths = frozenset(str(path.relative_to(repo)) for _, path in discover_test_modules(repo))
    modules = paths
    if isinstance(selected, TreeSelection):
        if selected.tree != source.tree:
            raise GuestUnavailable('the checkout changed after module selection')
        modules = frozenset(selected.paths)
        if not modules <= paths:
            raise GuestUnavailable('selected modules are absent from the checkout')
    coverage = ModuleCoverage.COMPLETE if modules == paths else ModuleCoverage.SUBSET
    return CandidateSource(source.head, source.commit, source.tree, source.origin_main, source.origin_url,
                           source.runner_commit, modules, coverage)


def runner_bootstrap(request: GuestRequest | GuestCommandRequest) -> bytes:
    manifest = json.dumps(request).encode('utf-8')
    record = tarfile.TarInfo('request.json')
    record.size = len(manifest)
    with BytesIO() as bootstrap:
        with tarfile.open(fileobj=bootstrap, mode='w') as archive:
            archive.addfile(record, BytesIO(manifest))
        return bootstrap.getvalue()


def guest_shell(settings: GuestSettings) -> str:
    return f'''set -euo pipefail
if [ "$(id -un)" != {shlex.quote(settings.guest_user)} ]; then
    printf 'Expected SSH account %s.\\n' {shlex.quote(settings.guest_user)} >&2
    exit 1
fi
checkout="$HOME/.claude"
if [ -L "$checkout" ] || [ -L "$checkout/.git" ]; then
    printf 'The guest main checkout must be a real directory.\\n' >&2
    exit 1
fi'''


GUEST_CHECKOUT_SETUP = '''
umask 077
mkdir -p -- "$checkout/.git"
cd "$checkout"'''

GUEST_CHECKOUT_IDENTITY = '''
machine_id=$(cat /etc/machine-id)
physical_home=$(CDPATH= cd -P -- "${checkout%/*}" >/dev/null && pwd -P)
physical_checkout="${physical_home%/}/.claude"'''


def _checkout_probe_output(stdout: str, stderr: str) -> str:
    return f'stdout={repr(stdout[:300])[:300]} stderr={repr(stderr[:300])[:300]}'


def read_guest_checkout(settings: GuestSettings, repo: Path) -> GuestCheckoutIdentity:
    shell = guest_shell(settings) + GUEST_CHECKOUT_IDENTITY + '''
printf 'checkout %s %s\\n' "$machine_id" "$physical_checkout"'''
    diagnostics: list[str] = []
    reason = 'the guest checkout probe returned an invalid identity'
    for _ in range(2):
        try:
            reply = subprocess.run(settings.command(shell), stdin=subprocess.DEVNULL, capture_output=True,
                                   timeout=GUEST_REF_TIMEOUT_SECONDS, check=False, env=guest_ssh_environment())
        except subprocess.TimeoutExpired as error:
            if not diagnostics:
                raise
            partial = _checkout_probe_output((error.stdout or b'').decode(errors='replace'),
                                             (error.stderr or b'').decode(errors='replace'))
            raise GuestUnavailable(f'{reason} in natedev checkout {str(repo)!r}. '
                                   + f'{diagnostics[0]} | retry timed out {partial}') from error
        stdout = reply.stdout.decode(errors='replace')
        identity = re.fullmatch(r'checkout ([0-9a-f]{32}) (/[^\r\n\0]*)\r?\n', stdout)
        if not reply.returncode and identity is not None:
            return GuestCheckoutIdentity(identity[1], identity[2])

        stderr = reply.stderr.decode(errors='replace')
        diagnostics.append(f'exit {reply.returncode} ' + _checkout_probe_output(stdout, stderr))
        if reply.returncode:
            reason = 'the guest checkout probe exited with an error'
            break
    raise GuestUnavailable(f'{reason} in natedev checkout {str(repo)!r}. ' + ' | '.join(diagnostics))


def guest_checkout_guard(settings: GuestSettings) -> str:
    identity = settings.checkout_identity
    shell = guest_shell(settings)
    if isinstance(identity, GuestCheckoutUnrecorded):
        return shell
    return shell + GUEST_CHECKOUT_IDENTITY + f'''
if [ "$machine_id" != {shlex.quote(identity.machine_id)} ]; then
    printf '%s\\n' {shlex.quote(GUEST_CHECKOUT_MACHINE_CHANGED)} >&2
    exit {GUEST_END_PENDING_STATUS}
fi
if [ "$physical_checkout" != {shlex.quote(identity.checkout)} ]; then
    printf 'The guest checkout differs from the saved checkout.\\n' >&2
    exit {GUEST_END_PENDING_STATUS}
fi'''


@dataclass(frozen=True)
class EmptyGuestMain:
    """The guest does not have a main commit."""


@dataclass(frozen=True)
class GuestMain:
    """Use the guest main commit as a bundle prerequisite."""

    commit: str


def guest_ssh_environment() -> dict[str, str]:
    environment = dict(os.environ)
    _ = environment.pop('BUILDLOG_PLACEMENT_SIDECAR', None)
    return environment


def inner_connect_failure[Output: (bytes, str)](
    reply: subprocess.CompletedProcess[Output], *, bundle_stream: bool = False,
) -> str:
    if reply.returncode == INNER_CONNECT_STATUS:
        if reply.stdout:
            return ''
    elif (not bundle_stream or reply.returncode != 0
          or reply.stdout not in (b'', b'\n\n', '', '\n\n')):
        return ''
    stderr = reply.stderr.decode(errors='replace') if isinstance(reply.stderr, bytes) else reply.stderr
    if bundle_stream:
        # Git can write this line when SSH closes the local bundle pipe.
        stderr = ''.join(line for line in stderr.splitlines(keepends=True) if line != 'error: pack-objects died\n')
    marker = INNER_CONNECT_MARKER + '\n'
    diagnostic = stderr.removeprefix(marker)
    return diagnostic.strip() if stderr != diagnostic and INNER_CONNECT_ERROR.fullmatch(diagnostic) else ''


def retry_guest_connect[Output: (bytes, str)](
    run: Callable[[float], subprocess.CompletedProcess[Output]], deadline: float, *,
    attempt_limit: int, bundle_stream: bool = False, on_refusal: Callable[[], None] | None = None,
    placement_probe: bool = False,
) -> subprocess.CompletedProcess[Output]:
    """Retry only when the inner SSH client could not connect."""
    diagnostic = ''
    attempts = 0
    while (remaining := deadline - monotonic()) > 0:
        try:
            reply = run(remaining)
        except OSError as error:
            # Placement records the earlier refusal as a completed probe.
            if not placement_probe or not attempts:
                raise
            raise GuestConnectionFailed(f'{diagnostic}. Cannot launch SSH attempt {attempts + 1}: {error}') from error
        attempts += 1
        diagnostic = inner_connect_failure(reply, bundle_stream=bundle_stream)
        if not diagnostic:
            return reply
        if on_refusal is not None:
            on_refusal()
        if attempts == attempt_limit or deadline - monotonic() <= CONNECT_RETRY_SECONDS:
            break
        sleep(CONNECT_RETRY_SECONDS)
    if not attempts:
        raise GuestConnectDeadlineBeforeLaunch('the guest connect deadline expired before SSH')
    suffix = 'attempt' if attempts == 1 else 'attempts'
    raise GuestConnectionFailed(f'{diagnostic} after {attempts} connect {suffix}')


# A runner takes one guest SSH command, its time limit and its environment.
type GuestSshRunner = Callable[[Sequence[str], float, Mapping[str, str]], subprocess.CompletedProcess[str]]


def run_guest_ssh(command: tuple[str, ...], timeout: float, *,
                  runner: GuestSshRunner | None = None) -> subprocess.CompletedProcess[str]:
    environment = guest_ssh_environment()
    environment['LC_ALL'] = 'C'
    if runner is not None:
        return runner(command, timeout, environment)
    return subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors='replace',
                          timeout=timeout, check=False, env=environment)


def ssh_could_not_connect(reply: subprocess.CompletedProcess[str]) -> bool:
    return (reply.returncode == 255 and not reply.stdout
            and SSH_CONNECT_ERROR.search(reply.stderr) is not None)


def record_guest_probe_failure(error: BaseException, *, wait_for_result_lock: bool = True) -> None:
    from scripts.mac_test import offload

    try:
        delay = conf.read('mac_test').number('unreachable_backoff_s')
        offload.write_backoff(time() + delay, TARGET, wait=wait_for_result_lock, strict=True)
    except (conf.Unusable, OSError) as backoff_error:
        error.add_note(f'Cannot record the {TARGET} backoff: {backoff_error}')


@contextmanager
def guest_probe(*, respect_backoff: bool = True, wait_for_result_lock: bool = True) -> Generator[Callable[[], None]]:
    """Record probe results. A running step can check its cleanup during backoff."""
    from scripts.mac_test import offload

    started_ns = offload.probe_start_ns(TARGET)
    if respect_backoff and isinstance(eligibility.read_backoff(time(), TARGET), eligibility.ActiveBackoff):
        raise GuestProbeBackoff('guest unreachable during retry backoff')

    def record_answer() -> None:
        with suppress(OSError):
            offload.record_reachable(TARGET, probe_started_ns=started_ns)

    try:
        yield record_answer
    except GuestConnectionFailed as error:
        record_guest_probe_failure(error, wait_for_result_lock=wait_for_result_lock)
        raise


def _record_guest_answer(stdout: str, record_answer: Callable[[], None]) -> str:
    output = stdout.removeprefix(_GUEST_ANSWER + '\n')
    if output != stdout:
        record_answer()
    return output


def read_guest_main(settings: GuestSettings, *, wait_limit_seconds: float = math.inf,
                    runner: GuestSshRunner | None = None, placement_probe: bool = False,
                    wait_for_result_lock: bool = True) -> GuestMain | EmptyGuestMain:
    shell = f'printf "%s\\n" {shlex.quote(_GUEST_ANSWER)}\n' + guest_shell(settings) + '''
if ! command -v bwrap >/dev/null 2>&1; then
    printf 'bwrap is absent from the guest PATH.\\n' >&2
    exit 127
fi
if [ -f "$checkout/.git/HEAD" ]; then
    git -C "$checkout" rev-parse --verify --quiet refs/heads/main || test "$?" -eq 1
fi'''
    command = settings.command(shell)
    deadline = monotonic() + min(settings.unreachable_wait_seconds, wait_limit_seconds)
    with guest_probe(wait_for_result_lock=wait_for_result_lock) as record_answer:
        reply = retry_guest_connect(lambda remaining: run_guest_ssh(command, min(GUEST_REF_TIMEOUT_SECONDS, remaining),
                                                                   runner=runner),
                                    deadline, attempt_limit=settings.connect_attempt_limit, placement_probe=placement_probe)
        output = _record_guest_answer(reply.stdout, record_answer)
        if reply.returncode:
            failure = GuestConnectionFailed if ssh_could_not_connect(reply) else GuestUnavailable
            raise failure(f'guest main probe exited {reply.returncode}: {reply.stderr.strip() or "no diagnostic"}')
        commit = output.strip()
        if not commit:
            return EmptyGuestMain()
        if re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', commit) is None:
            raise GuestUnavailable('the guest main probe returned an invalid commit ID')
        return GuestMain(commit)


class ArmedGuestAttemptRecord(TypedDict):
    """Save the proof inputs for a kept guest claim."""

    attempt: str
    machine_id: str
    boot_id: str
    deadline_ns: int
    guest_user: str
    checkout: str


@dataclass(frozen=True)
class ArmedGuestAttempt:
    """Identify the guest, its account and checkout, the run, and its deadline."""

    attempt: str
    machine_id: str
    boot_id: str
    deadline_ns: int
    guest_user: str
    checkout: str

    def to_record(self) -> ArmedGuestAttemptRecord:
        return ArmedGuestAttemptRecord(attempt=self.attempt, machine_id=self.machine_id,
                                       boot_id=self.boot_id, deadline_ns=self.deadline_ns,
                                       guest_user=self.guest_user, checkout=self.checkout)

    @classmethod
    def from_record(cls, record: ArmedGuestAttemptRecord) -> ArmedGuestAttempt:
        return cls(**record)


class GuestTookNoRun(GuestUnavailable):
    """The gate saw a refusal or received no start marker before the stream failed."""


class GuestPermissionUnknown(GuestTookNoRun):
    """The queue may hold consumed permission without giving the gate launch authorization."""

    def __init__(self, reason: str, claim: ProviderClaimReference) -> None:
        super().__init__(reason)
        self.claim: ProviderClaimReference = claim


class GuestConnectAttemptsFailed(GuestTookNoRun):
    """The command did not connect before its deadline."""


class GuestConnectDeadlineBeforeLaunch(GuestConnectAttemptsFailed):
    """The connect deadline elapsed before SSH started."""


class GuestConnectionFailed(GuestConnectAttemptsFailed):
    """An SSH client could not connect to one of the hosts."""


@dataclass(frozen=True)
class GuestNotStarted:
    """The gate can request a replacement after any required settlement.

    The reason names only the cause; the gate says that the guest took no run.
    """

    reason: str
    settlement_required: bool = False
    retry_before_settlement: bool = False


class GuestEndUnproven(GuestUnavailable):
    """The proof wait expired for an armed guest attempt."""

    def __init__(self, message: str, armed: ArmedGuestAttempt, *, retry_before_settlement: bool = False) -> None:
        super().__init__(message)
        self.armed: ArmedGuestAttempt = armed
        self.retry_before_settlement: bool = retry_before_settlement


class GuestLossCandidate(GuestEndUnproven):
    """The guest missed the outage deadline and its fence still needs a save."""

    def __init__(self, message: str, armed: ArmedGuestAttempt, outage_since: float) -> None:
        super().__init__(message, armed)
        self.outage_since: float = outage_since


class GuestOutage(GuestEndUnproven):
    """The guest missed the outage deadline and the route saved its fence."""

    def __init__(self, message: str, armed: ArmedGuestAttempt, outage_since: float,
                 saved_claim: claim_state.ClaimIdentity) -> None:
        super().__init__(message, armed)
        self.outage_since: float = outage_since
        self.saved_claim: claim_state.ClaimIdentity = saved_claim


class GuestEndSaveFailed(GuestEndUnproven):
    """The route could not save the state of an unproven guest end."""


GUEST_FOLDER_CLEARANCE = f'RECORD_PREFIX = {GUEST_FOLDER_RECORD_PREFIX!r}\nTARGET = {TARGET!r}\n' + '''\
import fcntl
import os
from pathlib import Path
import stat


def read_regular(path, directory):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags, dir_fd=directory), encoding='utf-8') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f'{path}: expected a regular file with one link')
        return stream.read()


def clear_build_folder(git, attempt):
    record = f'{RECORD_PREFIX}.{attempt}'
    try:
        folder = Path(read_regular(record, git).removesuffix('\\n'))
    except FileNotFoundError:
        return
    if not folder.is_absolute() or folder.name != TARGET or folder.parent.resolve() != folder.parent:
        raise ValueError(f'{folder}: invalid saved guest build folder')
    marker = folder.name + '.keep'
    try:
        parent = os.open(folder.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        os.unlink(record, dir_fd=git)
        os.fsync(git)
        return
    try:
        try:
            owner = read_regular(marker, parent).strip()
        except FileNotFoundError:
            owner = ''
        if owner == str(Path.cwd() / '.git' / record):
            name = folder.name + '.lock'
            lock = os.open(name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            try:
                status = os.fstat(lock)
                if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
                    raise ValueError(f'{folder}: invalid guest build folder lock')
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not os.path.samestat(status, os.stat(name, dir_fd=parent, follow_symlinks=False)):
                    raise ValueError(f'{folder}: the guest build folder lock changed')
                if read_regular(marker, parent).strip() != owner:
                    raise ValueError(f'{folder}: the guest build folder keep file changed')
                os.unlink(marker, dir_fd=parent)
                os.fsync(parent)
            finally:
                os.close(lock)
        os.unlink(record, dir_fd=git)
        os.fsync(git)
    finally:
        os.close(parent)
'''


GUEST_ARM_RECORDS = GUEST_FOLDER_CLEARANCE + '''\
import sys
import time

mode, prefix, cancel_prefix, attempt, placed_attempt, full_suffix, window, lock_name, descriptor = sys.argv[1:]
if not attempt or any(character not in '0123456789abcdefghijklmnopqrstuvwxyz-' for character in attempt):
    sys.exit('The guest attempt ID is invalid.')
git = os.open('.git', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW

def sync_checkout():
    os.fsync(git)
    for path in ('.', '..'):
        parent = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        os.fsync(parent)
        os.close(parent)

if placed_attempt:
    lock = int(descriptor)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit('The guest run lock is held.')
    path_stat = os.stat(lock_name, dir_fd=git, follow_symlinks=False)
    if not os.path.samestat(os.fstat(lock), path_stat):
        sys.exit('The guest run lock path changed.')
    refusal = f'{cancel_prefix}.refused.{placed_attempt}'
    if mode == 'recover':
        attempts = (placed_attempt, placed_attempt + full_suffix)
        armed = False
        for name in os.listdir(git):
            if name.startswith(prefix + '.') and name.rpartition('.')[2] in attempts:
                if not stat.S_ISREG(os.stat(name, dir_fd=git, follow_symlinks=False).st_mode):
                    sys.exit('The guest armed record must be a regular file.')
                armed = True
        try:
            os.close(os.open(refusal, flags, 0o600, dir_fd=git))
        except FileExistsError:
            if not stat.S_ISREG(os.stat(refusal, dir_fd=git, follow_symlinks=False).st_mode):
                sys.exit('The guest refusal record must be a regular file.')
        for candidate in attempts:
            clear_build_folder(git, candidate)
        sync_checkout()
        print('ended' if armed else 'not started', flush=True)
        sys.exit(0)
    try:
        os.stat(refusal, dir_fd=git, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        sys.exit('The guest attempt was refused.')
with open('/etc/machine-id', encoding='ascii') as identity:
    machine = identity.read().rstrip('\\n')
if len(machine) != 32 or any(character not in '0123456789abcdef' for character in machine):
    sys.exit('The guest machine ID is invalid.')
with open('/proc/sys/kernel/random/boot_id', encoding='ascii') as identity:
    boot = identity.read().strip()
deadline = time.clock_gettime_ns(time.CLOCK_BOOTTIME) + int(window) * 10**9
arm_prefix = f'{prefix}.placed' if placed_attempt else prefix
record = f'{arm_prefix}.{boot}.{deadline}.{attempt}'
os.close(os.open(record, flags, 0o600, dir_fd=git))
if placed_attempt:
    sync_checkout()
os.close(git)
print(f'armed {machine} {boot} {deadline} {os.getcwd()}', flush=True)
'''


def stop_ssh_process(process: subprocess.Popen[bytes]) -> None:
    while True:
        try:
            with suppress(ProcessLookupError):
                process_group.send_process_group(process.pid, signal.SIGKILL)
            _ = process.wait()
            return
        except KeyboardInterrupt:
            continue


def guest_arm_command(settings: GuestSettings, attempt: str, mode: Literal['arm', 'recover']) -> tuple[str, ...]:
    placed_attempt = (attempt.removesuffix(FULL_BUNDLE_RETRY_SUFFIX)
                      if attempt.startswith(PLACED_GUEST_ATTEMPT_PREFIX) else '')
    # Allow time for the arm reply, the connection, and the guest lock.
    window = min(GUEST_REF_TIMEOUT_SECONDS, settings.unreachable_wait_seconds)
    window += settings.unreachable_wait_seconds + SSH_CONNECT_TIMEOUT_SECONDS
    records = shlex.join(('python3', '-I', '-S', '-c', GUEST_ARM_RECORDS, mode, ARM_RECORD_PREFIX,
                          CANCEL_RECORD_PREFIX, attempt, placed_attempt, FULL_BUNDLE_RETRY_SUFFIX,
                          str(window), Path(RUN_LOCK_PATH).name, str(RUN_LOCK_FD)))
    command = open_run_lock_command(RUN_LOCK_FD, f'exec {records}') if placed_attempt else records
    shell = guest_checkout_guard(settings) + GUEST_CHECKOUT_SETUP + f'\nexec {command}'
    if mode == 'recover':
        shell = f'printf "%s\\n" {shlex.quote(_GUEST_ANSWER)}\n' + shell
    return settings.command(shell, pin_managed_process=mode == 'arm')


def arm_guest(settings: GuestSettings, attempt: str) -> ArmedGuestAttempt:
    try:
        command = guest_arm_command(settings, attempt, 'arm')
    except (OSError, ValueError) as error:
        raise GuestArmNotSent(str(error)) from error

    def send(remaining: float) -> subprocess.CompletedProcess[bytes]:
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, start_new_session=True, env=guest_ssh_environment())
        except (OSError, ValueError) as error:
            raise GuestArmNotSent(str(error)) from error
        with process:
            try:
                output, errors = process.communicate(timeout=min(GUEST_REF_TIMEOUT_SECONDS, remaining))
            except BaseException:
                stop_ssh_process(process)
                raise
        return subprocess.CompletedProcess(command, process.returncode, output, errors)

    response = retry_guest_connect(send, monotonic() + settings.unreachable_wait_seconds,
                                   attempt_limit=settings.connect_attempt_limit)
    if response.returncode:
        diagnostic = response.stderr.decode(errors='replace').strip() or 'no diagnostic'
        raise GuestUnavailable(f'guest arm exited {response.returncode}: {diagnostic}')
    reply = re.fullmatch(rb'armed ([0-9a-f]{32}) ([0-9a-f-]{36}) ([0-9]{1,20}) (/[^\n\0]*)\n', response.stdout)
    if reply is None:
        raise GuestUnavailable('the guest did not acknowledge the armed deadline')
    return ArmedGuestAttempt(attempt, reply[1].decode('ascii'), reply[2].decode('ascii'), int(reply[3]),
                             settings.guest_user, reply[4].decode(errors='replace'))


def armed_guest_checkout_shell(settings: GuestSettings, armed: ArmedGuestAttempt) -> str:
    return guest_shell(settings) + f'''
machine_id=$(cat /etc/machine-id) || exit {GUEST_END_PENDING_STATUS}
if [ "$machine_id" != {shlex.quote(armed.machine_id)} ]; then
    printf '%s\\n' {shlex.quote(GUEST_MACHINE_CHANGED)} >&2
    exit {GUEST_END_PENDING_STATUS}
fi
armed_checkout=$(cd -P -- "$checkout" 2>/dev/null && pwd -P) || armed_checkout=''
if [ "$armed_checkout" != {shlex.quote(armed.checkout)} ]; then
    printf 'The guest checkout differs from the armed checkout %s.\\n' {shlex.quote(armed.checkout)} >&2
    exit {GUEST_END_PENDING_STATUS}
fi''' + GUEST_CHECKOUT_SETUP


OPEN_RUN_LOCK = '''\
import os
import stat
import sys

path, number, shell = sys.argv[1:]
try:
    if os.path.islink(path):
        raise OSError('The guest run lock must not be a symlink.')
    directory, name = os.path.split(path)
    parent = os.open(directory, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        lock = os.open(name, flags, 0o600, dir_fd=parent)
    finally:
        os.close(parent)
    if not stat.S_ISREG(os.fstat(lock).st_mode):
        raise OSError('The guest run lock must be a regular file.')
except OSError as error:
    sys.exit(str(error))
descriptor = int(number)
if lock == descriptor:
    os.set_inheritable(lock, True)
else:
    os.dup2(lock, descriptor)
    os.close(lock)
os.execvp('bash', ['bash', '-c', shell])
'''


def open_run_lock_command(descriptor: int, shell: str) -> str:
    return shlex.join(('python3', '-I', '-S', '-c', OPEN_RUN_LOCK, RUN_LOCK_PATH, str(descriptor), shell))


GUEST_ATTEMPT_RECORDS = GUEST_FOLDER_CLEARANCE + '''\
import sys
import time

mode, arm_prefix, cancel_prefix, attempt, boot, deadline, lock_name, descriptor, placed_prefix, full_suffix, *arguments = sys.argv[1:]
with open('/proc/sys/kernel/random/boot_id', encoding='ascii') as identity:
    boot_id = identity.read().strip()
git = os.open('.git', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
arm_kind = f'{arm_prefix}.placed' if attempt.startswith(placed_prefix) else arm_prefix
arm = f'{arm_kind}.{boot}.{deadline}.{attempt}'
cancel = f'{cancel_prefix}.{boot}.{deadline}.{attempt}'
lock = int(descriptor)
path_stat = os.stat(lock_name, dir_fd=git, follow_symlinks=False)
if not os.path.samestat(os.fstat(lock), path_stat):
    sys.exit('The guest run lock path changed.')
if mode == 'cancel':
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    try:
        os.close(os.open(cancel, flags, 0o600, dir_fd=git))
    except FileExistsError:
        if not stat.S_ISREG(os.stat(cancel, dir_fd=git, follow_symlinks=False).st_mode):
            sys.exit('The guest cancel record must be a regular file.')
    clear_build_folder(git, attempt)
    now = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    for name in os.listdir(git):
        fields = name.split('.')
        if len(fields) == 4 and fields[0] in (arm_prefix, cancel_prefix) and fields[2].isdecimal() and name != cancel:
            _, record_boot, record_deadline, _ = fields
            if record_boot != boot_id or now >= int(record_deadline):
                os.unlink(name, dir_fd=git)
    sys.exit(0)

if boot_id != boot or time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= int(deadline):
    sys.exit('The guest armed deadline passed.')
try:
    if not stat.S_ISREG(os.stat(arm, dir_fd=git, follow_symlinks=False).st_mode):
        sys.exit('The guest armed record must be a regular file.')
except FileNotFoundError:
    sys.exit('The guest attempt has no armed record.')
try:
    os.stat(cancel, dir_fd=git, follow_symlinks=False)
except FileNotFoundError:
    pass
else:
    sys.exit('The guest attempt was cancelled.')
if attempt.startswith(placed_prefix):
    refusal = f'{cancel_prefix}.refused.{attempt.removesuffix(full_suffix)}'
    try:
        os.stat(refusal, dir_fd=git, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        sys.exit('The guest attempt was refused.')
if mode == 'lock':
    if time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= int(deadline):
        sys.exit('The guest armed deadline passed.')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit('The guest run lock is held.')
    if time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= int(deadline):
        fcntl.flock(lock, fcntl.LOCK_UN)
        sys.exit('The guest armed deadline passed.')
    sys.exit(0)
os.close(git)
group, shell = arguments
os.ftruncate(lock, 0)
os.write(lock, f'{group} {attempt}\\n'.encode('ascii'))
if time.clock_gettime_ns(time.CLOCK_BOOTTIME) >= int(deadline):
    sys.exit('The guest armed deadline passed.')
os.execvp('bash', ['bash', '-c', shell])
'''


def guest_attempt_command(mode: Literal['lock', 'start', 'cancel'], armed: ArmedGuestAttempt, descriptor: int) -> str:
    return shlex.join(('python3', '-I', '-S', '-c', GUEST_ATTEMPT_RECORDS, mode, ARM_RECORD_PREFIX, CANCEL_RECORD_PREFIX,
                       armed.attempt, armed.boot_id, str(armed.deadline_ns), Path(RUN_LOCK_PATH).name, str(descriptor),
                       PLACED_GUEST_ATTEMPT_PREFIX, FULL_BUNDLE_RETRY_SUFFIX))


def guest_group_signal_command() -> str:
    """The guest command that sends SIGNAL to process group GROUP through the shared check in process_group.py.

    Append the GROUP and SIGNAL arguments. The guest can run it before its checkout has scripts, so the command
    carries the source of the module.
    """
    return shlex.join(('python3', '-I', '-S', '-c', Path(process_group.__file__).read_text(encoding='utf-8')))


def run_shell(settings: GuestSettings, source: CheckoutSource, bootstrap_bytes: int, armed: ArmedGuestAttempt) -> str:
    object_format = 'sha256' if len(source.commit) == 64 else 'sha1'
    # Call both functions so an older runner cannot skip the placement check.
    guest_entry = '''from pathlib import Path
import sys
from scripts.build_targets.mac_linux import check_guest_placement, run_guest

request = Path(sys.argv[1])
raise SystemExit(check_guest_placement(request) or run_guest(request))'''
    checkout = f'''set -euo pipefail
if [ ! -f .git/mac-linux-owned ]; then
    if [ -n "$(find . -mindepth 1 -maxdepth 1 ! -name .git -print -quit)" ] ||
       {{ [ -f .git/HEAD ] && [ -n "$(git for-each-ref --count=1)" ]; }}; then
        printf 'The guest main checkout belongs to another tool.\\n' >&2
        exit 1
    fi
    mkdir -p -- .git
    touch .git/mac-linux-owned
fi
export PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
export CLAUDE_DISABLE_DATACLASS_CODE_CACHE=1
export USER={shlex.quote(settings.guest_user)} LOGNAME={shlex.quote(settings.guest_user)}
export USERNAME="$USER" LNAME="$USER"
unset DBUS_SESSION_BUS_ADDRESS SSH_AUTH_SOCK SSH_AGENT_PID SUDO_USER SUDO_UID SUDO_GID
unset XDG_CONFIG_HOME XDG_CACHE_HOME XDG_DATA_HOME XDG_STATE_HOME
unset GH_CONFIG_DIR GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN
unset CLAUDE_CONFIG_DIR CODEX_HOME CONF_DIR PYTHONPATH PYTHONHOME
if [ ! -f .git/HEAD ]; then
    git init -q --initial-branch=main --object-format={object_format}
fi
bootstrap="$PWD/{BOOTSTRAP_DIR}"
rm -rf -- "$bootstrap"
mkdir -p -- "$bootstrap/tmp"
trap 'rm -rf -- "$bootstrap"' EXIT
export TMPDIR="$bootstrap/tmp" XDG_CACHE_HOME="$bootstrap/cache"
head -c {bootstrap_bytes} | tar -xf - -C "$bootstrap"
if ! LC_ALL=C git bundle unbundle - >/dev/null 2>"$bootstrap/bundle-error"; then
    cat "$bootstrap/bundle-error" >&2
    if grep -Fq {shlex.quote(MISSING_PREREQUISITE_MESSAGE)} "$bootstrap/bundle-error"; then
        exit {MISSING_PREREQUISITE_STATUS}
    fi
    exit 1
fi
# natedev holds the link open for the run. If the link ends first, end the run group, which frees the run lock.
# The watcher is in the run group, so a group kill ends it too; the EXIT trap ends it after a normal end.
# At the link end it moves to a new session, because the shared check refuses the caller's own group.
read -r group _ < "/proc/$$/fd/{RUN_LOCK_FD}"
{{ while read -r _; do :; done; exec setsid {guest_group_signal_command()} "$group" KILL; }} <&0 >/dev/null 2>&1 {RUN_LOCK_FD}>&- &
watcher=$!
trap 'kill "$watcher" 2>/dev/null || :; rm -rf -- "$bootstrap"' EXIT
exec </dev/null
refuse_guest_reset() {{
    printf '%s\\n' "$1" >&2
    printf '%s\\n' {shlex.quote(run_refused_line(armed.attempt))}
    exit 1
}}
check_guest_git_config() {{
    if [[ -v GIT_WORK_TREE ]]; then
        refuse_guest_reset 'The guest Git environment sets GIT_WORK_TREE.'
    fi
    local scope worktree_config result status
    local -a config_args=()
    for scope in effective worktree; do
        if [[ "$scope" == worktree ]]; then
            # Git can leave the worktree configuration inactive.
            worktree_config=$(git rev-parse --git-path config.worktree)
            [[ -e "$worktree_config" || -L "$worktree_config" ]] || return 0
            config_args=(--file "$worktree_config")
        fi
        status=0
        result=$(env -u GIT_CONFIG git config --no-includes --show-scope --name-only "${{config_args[@]}}" \\
            --get-regexp '^(include(if[.].*)?[.]path|core[.]worktree)$') || status=$?
        if (( status == 0 )); then
            if [[ "$result" =~ [[:space:]]core[.]worktree($|[[:space:]]) ]]; then
                refuse_guest_reset "The guest Git configuration sets core.worktree: $result"
            fi
            refuse_guest_reset "The guest Git configuration contains an include: $result"
        fi
        if (( status != 1 )); then
            refuse_guest_reset 'Cannot check the guest Git configuration.'
        fi
    done
}}
check_guest_git_config
commit={shlex.quote(source.commit)}
origin_main={shlex.quote(source.origin_main)}
tree=$(git rev-parse --verify "$commit^{{tree}}")
if [ "$tree" != {shlex.quote(source.tree)} ]; then
    printf 'The bundle tree %s differs from the requested tree.\\n' "$tree" >&2
    exit 1
fi
git cat-file -e "$origin_main^{{commit}}"
git config remote.origin.url {shlex.quote(source.origin_url)}
git symbolic-ref HEAD refs/heads/main
git symbolic-ref refs/remotes/origin/HEAD {ORIGIN_MAIN}
printf 'update refs/heads/main %s\\nupdate {ORIGIN_MAIN} %s\\n' "$origin_main" "$origin_main" | git update-ref --stdin
git reset --hard -q "$origin_main"
check_guest_git_config
git archive {shlex.quote(source.runner_commit)} scripts config | tar -xf - -C "$bootstrap"
umask 022
VERIFY_PY_ENTRY="$bootstrap/{RUNNER_PATH}" "$bootstrap/scripts/lib/py" -c {shlex.quote(guest_entry)} "$bootstrap/request.json"'''
    lock = guest_attempt_command('lock', armed, RUN_LOCK_FD)
    start = guest_attempt_command('start', armed, RUN_LOCK_FD)
    locked_run = f'''set -euo pipefail
{lock} || exit {GUEST_NOT_LOCKED_STATUS}
printf '%s\\n' {shlex.quote(run_locked_line(armed.attempt))} >&2
exec timeout --signal=KILL {settings.guest_timeout_seconds} {start} "$BASHPID" {shlex.quote(checkout)}'''
    return armed_guest_checkout_shell(settings, armed) + f'\nexec setsid --wait {open_run_lock_command(RUN_LOCK_FD, locked_run)}'


def cleanup_shell(settings: GuestSettings, armed: ArmedGuestAttempt) -> str:
    cancel = guest_attempt_command('cancel', armed, 8)
    send_group = guest_group_signal_command()
    cleanup = f'''set -euo pipefail
lock="/proc/$$/fd/8"
prove_end() {{
    flock -x -n 8 || return 1
    if ! {cancel} || ! rm -rf -- {BOOTSTRAP_DIR}; then
        exit {GUEST_END_PENDING_STATUS}
    fi
    printf 'ended\\n'
    exit 0
}}
prove_end || :
read -r group owner < "$lock" || :
if [[ "$owner" == {shlex.quote(armed.attempt)} ]]; then
    if [[ "$group" =~ ^[1-9][0-9]{{0,9}}$ ]] && (( group > 1 && group <= 2147483647 )); then
        if [[ /proc/$group/fd/{RUN_LOCK_FD} -ef "$lock" ]]; then
            {send_group} "$group" KILL 2>/dev/null || :
        fi
    else
        printf 'The guest process group ID is invalid.\\n' >&2
    fi
fi
for ((retry = 0; retry < {GUEST_KILL_GRACE_SECONDS * 10}; retry++)); do
    prove_end || sleep 0.1
done
prove_end || :
printf '%s\\n' {shlex.quote(_GUEST_RUN_LOCK_HELD)} >&2
exit {GUEST_END_PENDING_STATUS}'''
    return (f'printf "%s\\n" {shlex.quote(_GUEST_ANSWER)}\n' + armed_guest_checkout_shell(settings, armed)
            + f'\nexec {open_run_lock_command(8, cleanup)}')


@dataclass(frozen=True)
class GuestEndProven:
    """The guest ended the attempt under the run lock."""


@dataclass(frozen=True)
class GuestEndPending:
    detail: str


@dataclass(frozen=True)
class GuestEndAnsweredPending(GuestEndPending):
    """The cleanup command answered without end proof."""


@dataclass(frozen=True)
class GuestEndDifferentMachine(GuestEndAnsweredPending):
    """A guest with a different machine ID answered the cleanup request."""


@dataclass(frozen=True)
class GuestEndLocalFailure(GuestEndPending):
    """A local error stopped the end proof request."""


@dataclass(frozen=True)
class GuestEndTransportPending(GuestEndPending):
    """An SSH client reported a transport failure during cleanup."""

    keepalive_expired: bool = False


@dataclass(frozen=True)
class GuestEndConnectPending(GuestEndTransportPending):
    """The inner SSH client could not connect for this proof request."""


@dataclass(frozen=True)
class GuestNotStartedProven:
    """The guest received no arm command or recorded a refusal before it armed."""


def _run_guest_end_probe(command: tuple[str, ...], timeout: float, *,
                         respect_backoff: bool) -> subprocess.CompletedProcess[str]:
    with guest_probe(respect_backoff=respect_backoff) as record_answer:
        reply = run_guest_ssh(command, timeout)
        if respect_backoff and (ssh_could_not_connect(reply) or inner_connect_failure(reply)):
            raise GuestConnectionFailed(reply.stderr.strip())
        if reply.returncode == 255:
            if respect_backoff:
                raise GuestUnavailable(reply.stderr.strip() or 'cleanup SSH exited 255')
            return reply
        output = _record_guest_answer(reply.stdout, record_answer)
        return subprocess.CompletedProcess(command, reply.returncode, output, reply.stderr)


def run_guest_end_probe(command: tuple[str, ...], timeout: float) -> subprocess.CompletedProcess[str]:
    return _run_guest_end_probe(command, timeout, respect_backoff=True)


def recover_guest_launch(settings: GuestSettings, attempt: str) -> GuestEndProven | GuestNotStartedProven | GuestEndPending:
    command = guest_arm_command(settings, attempt, 'recover')
    try:
        reply = run_guest_end_probe(command, GUEST_CLEANUP_TIMEOUT_SECONDS)
    except (GuestUnavailable, OSError, subprocess.TimeoutExpired) as error:
        return GuestEndPending(str(error) or type(error).__name__)
    if reply.returncode == 0 and reply.stdout == 'not started\n':
        return GuestNotStartedProven()
    if reply.returncode == 0 and reply.stdout == 'ended\n':
        return GuestEndProven()
    reason = reply.stderr.strip()
    if reply.returncode == GUEST_END_PENDING_STATUS and not reply.stdout and reason == GUEST_CHECKOUT_MACHINE_CHANGED:
        return GuestEndDifferentMachine(reason)
    return GuestEndPending(reason or f'guest recovery exited {reply.returncode}')


def prove_guest_end(settings: GuestSettings, armed: ArmedGuestAttempt, *,
                    proof_deadline: float = math.inf) -> GuestEndProven | GuestEndPending:
    return _prove_guest_end(settings, armed, partial(_run_guest_end_probe, respect_backoff=False),
                            proof_deadline=proof_deadline)


def _prove_guest_end(settings: GuestSettings, armed: ArmedGuestAttempt,
                     run: Callable[[tuple[str, ...], float], subprocess.CompletedProcess[str]], *,
                     proof_deadline: float = math.inf) -> GuestEndProven | GuestEndPending:
    if settings.guest_user != armed.guest_user:
        # The run lock lives in the armed account's checkout; another account cannot prove its end.
        return GuestEndPending(f'The guest account changed from {armed.guest_user} to {settings.guest_user}.')
    try:
        command = settings.command(cleanup_shell(settings, armed))
        now = monotonic()
        if now >= proof_deadline:
            return GuestEndPending('The proof deadline expired before cleanup SSH.')
        reply = run(command, min(GUEST_CLEANUP_TIMEOUT_SECONDS, settings.unreachable_wait_seconds, proof_deadline - now))
    except OSError as error:
        return GuestEndLocalFailure(str(error) or type(error).__name__)
    except subprocess.TimeoutExpired as error:
        diagnostics = error.stderr.decode(errors='replace') if isinstance(error.stderr, bytes) else error.stderr
        if isinstance(diagnostics, str) and any(map(eligibility.ssh_local_error, diagnostics.splitlines())):
            return GuestEndLocalFailure(diagnostics.strip())
        return GuestEndPending(str(error) or type(error).__name__)
    except GuestUnavailable as error:
        return GuestEndPending(str(error) or type(error).__name__)
    if reply.returncode == 0 and reply.stdout.strip() == 'ended':
        return GuestEndProven()
    reason = reply.stderr.strip() or f'cleanup SSH exited {reply.returncode}'
    if reply.returncode == GUEST_END_PENDING_STATUS and not reply.stdout and reason == GUEST_MACHINE_CHANGED:
        return GuestEndDifferentMachine(reason)
    diagnostics = reply.stderr.splitlines()
    if reply.returncode and any(map(eligibility.ssh_local_error, diagnostics)):
        return GuestEndLocalFailure(reason)
    if diagnostic := inner_connect_failure(reply):
        return GuestEndConnectPending(diagnostic)
    if reply.returncode == 255 and not reply.stdout:
        if any(map(eligibility.ssh_transport_failed, diagnostics)):
            return GuestEndTransportPending(reason, any(map(eligibility.ssh_keepalive_expired, diagnostics)))
        return GuestEndPending(reason)
    return GuestEndAnsweredPending(reason)


def prove_kept_guest_end(armed: ArmedGuestAttempt) -> GuestEndProven | GuestEndPending:
    """Check whether the guest run for a kept claim has ended."""
    try:
        settings = read_settings(conf.read('build_targets'))
    except (GuestUnavailable, OSError, ValueError) as error:
        return GuestEndPending(str(error) or type(error).__name__)
    return _prove_guest_end(settings, armed, run_guest_end_probe)


MANAGED_GUEST_HOPS = ('mac', 'linux-guest')
MANAGED_GUEST_SSH_OPTIONS = ('-o', 'HostName=127.0.0.1', '-o', 'ProxyCommand=none', '-o', 'ControlPath=none', '-p', '31022')
MANAGED_GUEST_PROCESS = '''\
mac_hardware_uuid() {
    hardware=$(/usr/sbin/ioreg -rd1 -c IOPlatformExpertDevice) || return 1
    printf '%s\\n' "$hardware" | /usr/bin/awk -F '"' '
        $2 == "IOPlatformUUID" { count++; uuid = tolower($4) }
        END { if (count != 1 || !uuid) exit 1; print uuid }'
}

managed_guest_process() {
    TZ=UTC0
    export TZ
    manager=$(/bin/launchctl print system/org.nixos.linux-builder) || return 1
    job=$(printf '%s\\n' "$manager" | /usr/bin/awk '/^[[:space:]]*pid = [0-9]+$/ {print $3}')
    case "$job" in ''|*[!0-9]*) return 1 ;; esac
    processes=$(/bin/ps -axww -o pid=,ppid=,lstart=,args=) || return 1
    printf '%s\\n' "$processes" | /usr/bin/awk -v job="$job" -v old="${1-}" '
        {
            parent[$1] = $2
            identity = $1 " " $3 " " $4 " " $5 " " $6 " " $7
            if (identity == old) old_live = 1
        }
        $8 ~ /(^|\\/)qemu-system-[[:alnum:]_-]+$/ {
            count++
            if ($0 ~ /[ ,]hostfwd=tcp:127[.]0[.]0[.]1:31022-:22([ ,]|$)/) {
                vm = $1
                vm_identity = identity
            }
        }
        END {
            if (old_live || count != 1 || !vm) exit 1
            for (pid = vm; pid in parent && pid > 1 && !seen[pid]++; pid = parent[pid]) {
                if (pid == job) { print job, vm_identity; exit 0 }
            }
            exit 1
        }'
}
'''


def managed_guest_arm(inner: str, managed: ManagedGuest) -> str:
    shell = MANAGED_GUEST_PROCESS + f'''\
hardware=$(mac_hardware_uuid) || exit 1
[ "$hardware" = {shlex.quote(managed.mac_hardware_uuid)} ] || exit 1
before=$(managed_guest_process) || exit 1
[ "${{before#* }}" = {shlex.quote(managed.process.identity)} ] || exit 1
(
{inner}
) || exit $?
after=$(managed_guest_process) || exit 1
[ "$before" = "$after" ]
'''
    return 'LC_ALL=C /bin/sh -c ' + shlex.quote(shell)


def read_managed_guest(settings: GuestSettings, *, retired: ManagedGuestProcess | None = None
                       ) -> tuple[str, ManagedGuest] | None:
    """Read the Mac and guest identities while the managed process stays stable."""
    if settings.ssh_hops != MANAGED_GUEST_HOPS:
        return None
    nested = shlex.join(('/usr/bin/ssh', *SSH_OPTIONS, '-o', f'ConnectTimeout={SSH_CONNECT_TIMEOUT_SECONDS}',
                        *MANAGED_GUEST_SSH_OPTIONS, '-l', settings.guest_user, settings.ssh_hops[1], 'cat /etc/machine-id'))
    original = shlex.quote(retired.identity) if retired is not None else "''"
    shell = MANAGED_GUEST_PROCESS + f'''\
hardware=$(mac_hardware_uuid) || exit 1
before=$(managed_guest_process {original}) || exit 1
machine=$({nested}) || exit 1
after=$(managed_guest_process {original}) || exit 1
[ "$before" = "$after" ] || exit 1
printf 'managed guest %s %s %s\\n' "$hardware" "$machine" "${{before#* }}"
'''
    command = _mac_guest_command(settings.ssh_hops[0], shell)
    reply = run_guest_ssh(command, min(GUEST_CLEANUP_TIMEOUT_SECONDS, settings.unreachable_wait_seconds))
    receipt = re.fullmatch(r'managed guest ([^ ]+) ([0-9a-f]{32}) ([^\n]+)\n', reply.stdout)
    if reply.returncode != 0 or receipt is None:
        return None
    mac_uuid = claim_state.mac_machine_id(receipt[1])
    process = ManagedGuestProcess.read(receipt[3])
    if mac_uuid is None or process is None:
        return None
    return receipt[2], ManagedGuest(mac_uuid, process)


def _mac_guest_command(host: str, shell: str) -> tuple[str, ...]:
    return ('ssh', '-o', f'ConnectTimeout={SSH_CONNECT_TIMEOUT_SECONDS}', *SSH_OPTIONS,
            host, 'LC_ALL=C /bin/sh -c ' + shlex.quote(shell))


def managed_guest_replaced(launch: GuestLaunchRecovery, original: ManagedGuest | LegacyGuestRetirement) -> bool:
    """Check retirement on the recorded Mac route."""
    if re.fullmatch(r'[0-9a-f]{32}', launch.checkout.machine_id) is None:
        return False
    if isinstance(original, ManagedGuest):
        expected_mac = original.mac_hardware_uuid
    elif isinstance(original.mac_identity, LegacyMacIdentityKnown):
        expected_mac = original.mac_identity.hardware_uuid
    else:
        return False
    settings = read_settings(conf.read('build_targets'))
    if (settings.ssh_hops, settings.guest_user) != (launch.ssh_hops, launch.guest_user):
        return False
    answer = read_managed_guest(settings, retired=original.process if isinstance(original, ManagedGuest) else None)
    if answer is None:
        return False
    machine, managed = answer
    if machine == launch.checkout.machine_id or managed.mac_hardware_uuid != expected_mac:
        return False
    if isinstance(original, ManagedGuest):
        return managed.process != original.process
    # The manager proves that the only QEMU process started after the attempt prepared to arm.
    return 0 < launch.awaiting_arm_at < managed.process.started_at


@dataclass
class GuestEndWait:
    """Ask the guest for proof that the run ended, until it gives it or the unreachable wait expires.

    The first miss sets the outage deadline. A call after an interrupt keeps that deadline.
    """

    settings: GuestSettings
    armed: ArmedGuestAttempt
    outage: eligibility.MacOutageWindow | None = None
    deadline: float = math.inf
    retry: bool = False
    proven: bool = False
    first_failure: str = ''
    local_failure: GuestEndLocalFailure | None = None
    connect_attempts: int = 0

    def run(self) -> None:
        while not self.proven and self.local_failure is None:
            now = monotonic()
            if self.deadline == math.inf:
                self.deadline = now + self.settings.unreachable_wait_seconds
            deadline = self.outage.deadline if self.outage is not None else self.deadline
            remaining = deadline - now
            if remaining <= 0:
                return
            if self.retry:
                short_retry = 0 < self.connect_attempts < self.settings.connect_attempt_limit
                pause = CONNECT_RETRY_SECONDS if short_retry else SSH_CONNECT_TIMEOUT_SECONDS
                sleep(min(pause, remaining))
                if monotonic() >= deadline:
                    return
                if not short_retry:
                    self.connect_attempts = 0
            self.retry = True
            self.connect_attempts += 1
            probe_started, probe_at = monotonic(), time()
            proof = prove_guest_end(self.settings, self.armed, proof_deadline=deadline)
            if not isinstance(proof, GuestEndConnectPending):
                self.connect_attempts = 0
            if isinstance(proof, GuestEndLocalFailure):
                self.local_failure = proof
                return
            if isinstance(proof, (GuestEndProven, GuestEndAnsweredPending)):
                self.outage = None
            elif isinstance(proof, GuestEndTransportPending) and self.outage is None:
                at, started = (time(), monotonic()) if proof.keepalive_expired else (probe_at, probe_started)
                self.outage = eligibility.mac_outage_window(self.settings.unreachable_wait_seconds, at, started,
                                                            keepalive_expired=proof.keepalive_expired)
                deadline = self.outage.deadline
            if monotonic() >= deadline:
                return
            if isinstance(proof, GuestEndProven):
                self.proven = True
            elif not self.first_failure:
                self.first_failure = proof.detail

    def unreachable(self, *, retry_before_settlement: bool = False,
                    loss: eligibility.MacOutageWindow | None = None) -> GuestEndUnproven:
        guest = self.settings.ssh_hops[-1]
        detail = (f'guest unreachable: {guest} did not confirm the run ended '
                  + f'within {self.settings.unreachable_wait_seconds} seconds ({target_config.UNREACHABLE_WAIT_KEY})')
        error = (GuestLossCandidate(detail, self.armed, loss.outage_since) if loss is not None
                 else GuestEndUnproven(detail, self.armed, retry_before_settlement=retry_before_settlement))
        if self.first_failure:
            error.add_note(f'First cleanup failure: {self.first_failure}')
        if self.local_failure is not None:
            error.add_note(self.local_failure.detail)
        return error

    def cleanup_detail(self) -> str:
        return 'Guest cleanup: ended' + (f' after {self.first_failure}' if self.first_failure else '')


def first_raised(first: BaseException | None, error: BaseException) -> BaseException:
    """Keep the first error. An interrupt replaces an earlier error that is not an interrupt."""
    return error if first is None or (isinstance(first, Exception) and not isinstance(error, Exception)) else first


class BundleForm(StrEnum):
    FIRST = 'first'
    DELTA = 'delta'


class BundleReason(StrEnum):
    FIRST_RUN = 'the guest has no main commit'
    SOURCE_LACKS_BASE = 'the guest main commit is absent from the source repository'
    GUEST_LACKS_PREREQUISITE = 'the guest lacks a Git bundle prerequisite'
    DELTA = 'the guest accepted the delta bundle'


@dataclass(frozen=True)
class FullBundle:
    """Send the complete Git history for the candidate, origin/main, and runner."""

    reason: BundleReason


@dataclass(frozen=True)
class DeltaBundle:
    """Exclude the Git history that the guest main already has."""

    base: str


@dataclass(frozen=True)
class BundleSend:
    """The arguments of the bundle stream, and the form and reason that the gate result records."""

    base: str
    header: str
    form: BundleForm
    reason: BundleReason


@dataclass(frozen=True)
class BundleSizeUnavailable:
    """The stream gave no usable bundle byte count."""


@dataclass(frozen=True)
class GuestReply:
    result: str
    bundle_bytes: int | BundleSizeUnavailable
    bundle_form: BundleForm
    bundle_reason: BundleReason
    stream_report: str
    tests_started: bool


@contextmanager
def bundle_refs(repo: Path, source: CheckoutSource, attempt: str) -> Generator[str]:
    """Keep named bundle tips for the duration of the transfer."""
    from scripts.production.gate import checked_git

    prefix = f'refs/mac-linux/{attempt}'
    tips = source.bundle_tips()
    active_error: BaseException | None = None
    try:
        for name, commit in tips.items():
            _ = checked_git(repo, 'update-ref', f'{prefix}/{name}', commit)
        yield prefix
    except BaseException as error:
        active_error = error
        raise
    finally:
        failure = active_error
        for tip in tips:
            ref = f'{prefix}/{tip}'
            try:
                _ = checked_git(repo, 'update-ref', '-d', ref)
            except BaseException as error:
                if failure is None:
                    failure = error
                elif (isinstance(error, Exception) or isinstance(failure, GuestEndUnproven)
                      or not isinstance(failure, Exception)):
                    failure.add_note(f'Cannot remove bundle ref {ref}: {error}')
                    if isinstance(failure, GuestEndUnproven):
                        failure.retry_before_settlement = False
                else:
                    # An interrupt must end the route, never a retry that catches the earlier error.
                    error.add_note(f'Interrupted while handling: {failure!r}')
                    failure = error
        if failure is not None and failure is not active_error:
            raise failure


def empty_delta_header(repo: Path, source: CheckoutSource, basis: DeltaBundle, prefix: str) -> str:
    from scripts.production.gate import checked_git

    tips = source.bundle_tips()
    if checked_git(repo, 'rev-list', '--max-count=1', *tips.values(), f'^{basis.base}'):
        return ''
    object_format = 'sha256' if len(source.commit) == 64 else 'sha1'
    # Git refuses to create a bundle when the prerequisite already has all the tips.
    refs = ''.join(f'{commit} {prefix}/{name}\n' for name, commit in tips.items())
    return f'# v3 git bundle\n@object-format={object_format}\n-{basis.base} guest main\n{refs}\n'


# Without a count argument, the SSH output is the stream output. With one, send the SSH result to
# descriptor 3, use descriptor 4 to collect the byte count, and print the count last.
# After the bundle, the SSH input stays open while natedev holds the link (guest_link). The guest ends the run
# when its input ends first.
STREAM_SOURCE = '''
prefix=$1
base=$2
header=$3
count=$4
exec {link}<&"$5"
shift 5
bundle() {
    if [ -n "$header" ]; then
        printf '%s' "$header" && git pack-objects --stdout </dev/null
    else
        local refs=("--glob=$prefix/*")
        if [ -n "$base" ]; then
            refs+=("^$base")
        fi
        git bundle create - "${refs[@]}"
    fi
}
send() {
    if [ -n "$count" ]; then
        IFS= read -r guest_connect_timeout || exit 1
        printf '%s\\n' "$guest_connect_timeout" || exit 1
        # Keep this sender as one process until the guest accepts the command.
        IFS= read -r upload || exit 1
        { cat && bundle; } | tee >(wc -c >&4) || exit
    else
        { cat && bundle; } || exit
    fi
    exec cat <&"$link"
}
linked_ssh() {
    exec {input}< <(send)
    sender=$!
    "$@" <&"$input" {input}<&- 3>&- 4>&-
    status=$?
    exec {input}<&-
    kill "$sender" 2>/dev/null
    return "$status"
}
if [ -z "$count" ]; then
    linked_ssh "$@"
    exit
fi
exec 3>&1
size=$(
    exec 4>&1
    linked_ssh "$@" >&3
)
status=$?
if [ -n "$size" ] || [ "$status" -eq 0 ]; then printf '\\n%s\\n' "$size"; fi
exit "$status"
'''


@contextmanager
def guest_link() -> Generator[int]:
    """Hold the link to the guest run for the block, and yield the descriptor that the stream reads.

    The link ends when the block ends, or when this process ends by any signal. The guest then ends a run that
    is still active, and so frees the run lock with no cleanup from natedev.
    """
    link, hold = os.pipe()
    try:
        yield link
    finally:
        os.close(hold)
        os.close(link)


def _guest_queue_query(request: ExecutionReport | PlacementStatusRequest, *, deadline: float, timeout: float) -> Reply:
    """Send one request within the queue query deadline."""
    from scripts.build_queue import admission_protocol as wire

    def remaining() -> float:
        left = deadline - monotonic()
        if left <= 0:
            raise TimeoutError
        return left

    try:
        address = str(wire.admission_socket_path())
        outgoing = wire.encode_request(request).encode()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(remaining())
            connection.connect(address)
            connection.settimeout(remaining())
            connection.sendall(outgoing)
            pending = bytearray()
            while True:
                connection.settimeout(remaining())
                data = connection.recv(65536)
                if not data:
                    raise wire.AdmissionUnavailable('the queue closed the connection')
                if (end := data.find(b'\n')) >= 0:
                    pending.extend(data[:end])
                    response = wire.parse_reply(bytes(pending), request)
                    break
                pending.extend(data)
    except TimeoutError as error:
        raise wire.AdmissionUnavailable(f'no answer in {timeout:g} s') from error
    if isinstance(response, wire.Refused):
        raise wire.AdmissionUnavailable(response.reason)
    return response


def send_guest_execution(request: ExecutionReport, *, deadline: float, timeout: float) -> DispatchStatus:
    """Send one execution report within the queue query deadline."""
    from scripts.build_queue import admission_protocol as wire

    response = _guest_queue_query(request, deadline=deadline, timeout=timeout)
    if not isinstance(response, wire.DispatchStatus):
        raise wire.AdmissionUnavailable('invalid execution report answer')
    return response


def guest_permission_consumed(assignment: PlacementAssignment, claim: ProviderClaimReference) -> bool:
    """Check whether the queue saved consumed permission for this launch claim."""
    from scripts.build_queue import admission_client, admission_protocol as wire, admission_wire, placement

    query = admission_wire.PlacementStatusRequest(assignment.episode, assignment.attempt, include_permission=True,
                                                  code_version=admission_client.LOADED_ADMISSION_CODE_VERSION)
    try:
        with conf.diagnostics(report=False):
            timeout = conf.read('build_admission').number('query_timeout_seconds')
        reply = _guest_queue_query(query, deadline=monotonic() + timeout, timeout=timeout)
    except (wire.AdmissionUnavailable, OSError, ValueError):
        return False
    return (isinstance(reply, admission_wire.PlacementStatusReply)
            and isinstance(saved := reply.status, admission_wire.KnownPlacementStatus)
            and saved.assignment == assignment and saved.claim == claim
            and isinstance(saved.state, placement.CurrentAssignment)
            and isinstance(saved.permission, placement.PermissionConsumed))


def guest_start_execution(armed: ArmedGuestAttempt, attempt: str, folder_payload: bytes
                          ) -> execution_identity.CloudExecution | execution_identity.GuestExecution:
    if folder_payload:
        from scripts.aws_target import ledger

        fields = ledger.mapping(cast(object, json.loads(folder_payload)))
        folder, home = fields.get('folder'), fields.get('home')
        if not isinstance(folder, str) or not isinstance(home, str):
            raise ValueError('the guest start report lacks a folder or home')
        return execution_identity.GuestExecution(TARGET, attempt, folder, home)
    return execution_identity.CloudExecution(TARGET, armed.boot_id, armed.machine_id, attempt)


def report_guest_start(armed: ArmedGuestAttempt, dispatch: GuestGateDispatch, *,
                       deadline: float, timeout: float, folder_payload: bytes = b'') -> None:
    from scripts.build_queue import admission_client, admission_protocol as wire, placement

    assignment = dispatch.assignment
    execution = guest_start_execution(armed, assignment.attempt, folder_payload)
    request = wire.ExecutionReport(admission_client.request_id(), assignment, dispatch.claim,
                                   execution_identity.ObservedExecution(execution),
                                   code_version=admission_client.LOADED_ADMISSION_CODE_VERSION)
    response = send_guest_execution(request, deadline=deadline, timeout=timeout)
    if (response.assignment != assignment or not isinstance(response.state, placement.CurrentAssignment)
            or not isinstance(response.permission, placement.PermissionConsumed) or response.reason):
        raise wire.AdmissionUnavailable(response.reason or 'the queue did not confirm the guest attempt')


def _append_guest_end(dispatch: GuestGateDispatch, evidence: GuestEndProven | GuestNotStartedProven | ArmedGuestAttempt,
                      detail: str) -> None:
    from scripts.build_queue.execution_identity import attempt_key

    assignment = dispatch.assignment
    _write_guest_end(attempt_key(assignment.episode, assignment.attempt), dispatch.claim.claim_id, evidence, detail)


def _write_guest_end(key: str, claim: str,
                     evidence: GuestEndProven | GuestNotStartedProven | ArmedGuestAttempt,
                     detail: str, *, outage: GuestLossCandidate | None = None,
                     check: Callable[[], None] | None = None) -> None:
    row: dict[str, object] = {'attempt': key, 'claim': claim, 'detail': detail, 'written_at': time()}
    if isinstance(evidence, ArmedGuestAttempt):
        row['result'] = 'unproven'
        row['armed'] = evidence.to_record()
        if outage is not None:
            row['outage'] = 'GUEST_END_UNPROVEN'
            row['outage_since'] = outage.outage_since
    else:
        row['result'] = 'proven' if isinstance(evidence, GuestEndProven) else 'not started'
    _append_guest_end_row(row, check=check)


def _append_guest_end_row(row: dict[str, object], *, check: Callable[[], None] | None = None) -> None:
    path = target_config.mac_linux_end_proof_journal()
    directory = path.parent
    state_root = directory.parent
    directory.mkdir(exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, 'a+b') as journal:
        fcntl.flock(journal, fcntl.LOCK_EX)
        if check is not None:
            check()
        if os.fstat(fd).st_size:
            _ = journal.seek(-1, os.SEEK_END)
            if journal.read(1) != b'\n':
                # Keep the old bytes and end the damaged line before the new row.
                _ = journal.write(b'\n')
        _ = journal.write((json.dumps(row) + '\n').encode())
        journal.flush()
        os.fsync(fd)
        # A previous writer can leave the journal directory visible before it reaches disk.
        atomic_file.sync_folder(directory)
        atomic_file.sync_folder(state_root)


@dataclass(frozen=True)
class GuestEndRecovery:
    """The exact Mac claim and guest run that still need an end proof."""

    key: str
    claim: str
    armed: ArmedGuestAttempt
    launch: GuestLaunchRecovery | None = None


@dataclass(frozen=True)
class GuestLaunchHolder:
    """The gate process holds the guest attempt."""

    pid: int
    start: str

    def may_be_live(self) -> bool:
        current = process_start.process_start(self.pid)
        return (isinstance(current, process_start.Started) and current.start == self.start
                or isinstance(current, process_start.Unreadable))


@dataclass(frozen=True)
class GuestLaunchRecovery:
    """The journal identifies the guest and the gate that can arm it."""

    key: str
    claim: str
    ssh_hops: tuple[str, str]
    guest_user: str
    checkout: GuestCheckoutIdentity
    holders: tuple[GuestLaunchHolder, ...] = ()
    retirement_evidence: ManagedGuest | LegacyGuestRetirement | GuestRetirementEvidenceUnavailable = MISSING_MAC_IDENTITY
    awaiting_arm_at: float = 0


@dataclass(frozen=True)
class GuestLaunchUnrecorded:
    """Recovery has no journal entry for the attempt."""


@dataclass(frozen=True)
class EndProofSaved:
    """The journal contains end proof for the attempt."""


class GuestEndRefused(ValueError):
    """The hand command cannot end this guest row."""


GUEST_HOLDER_LIVE = 'The Mac Linux launch holder can still be live.'


def _record_guest_launch(assignment: PlacementAssignment, claim: claim_state.ClaimIdentity,
                         settings: GuestSettings) -> GuestLaunchRecovery:
    from scripts.build_queue.execution_identity import attempt_key

    pid = os.getpid()
    start = process_start.process_start(pid)
    if not isinstance(start, process_start.Started):
        raise GuestTookNoRun('the gate process has no start time to hold the launch permission')
    identity = settings.checkout_identity
    assert isinstance(identity, GuestCheckoutIdentity)
    key = attempt_key(assignment.episode, assignment.attempt)
    holder = GuestLaunchHolder(pid, start.start)
    launch = GuestLaunchRecovery(key, claim.claim_id, settings.ssh_hops, settings.guest_user, identity, (holder,))
    row: dict[str, object] = {'attempt': key, 'claim': claim.claim_id,
        'result': 'awaiting arm', 'detail': 'The gate prepared to request launch permission',
        'written_at': time(), 'mac_host': settings.ssh_hops[0], 'guest_host': settings.ssh_hops[1],
        'guest_user': settings.guest_user, 'guest_checkout': {'machine_id': identity.machine_id, 'path': identity.checkout},
        'holder': {'pid': holder.pid, 'start': holder.start}}
    with suppress(OSError, subprocess.SubprocessError):
        answer = read_managed_guest(settings)
        if answer is not None and answer[0] == identity.machine_id:
            managed = answer[1]
            row['mac_hardware_uuid'] = managed.mac_hardware_uuid
            row['managed_process'] = managed.process.identity
            launch = replace(launch, retirement_evidence=managed)
    _append_guest_end_row(row)
    return launch


def _release_guest_launch(launch: GuestLaunchRecovery) -> None:
    holder, = launch.holders
    _append_guest_end_row({'attempt': launch.key, 'claim': launch.claim, 'result': 'arm abandoned',
                           'detail': 'The gate gave up the attempt', 'written_at': time(),
                           'holder': {'pid': holder.pid, 'start': holder.start}})


def _read_guest_end(episode: str, attempt: int, *, for_alert: bool = False, require_holder_ended: bool = False,
                    claim_id: str = ''
                    ) -> EndProofSaved | Pending | GuestEndRecovery | GuestLaunchRecovery | GuestLaunchUnrecorded:
    from scripts.aws_target import ledger
    from scripts.build_queue.execution_identity import attempt_key
    from scripts.build_queue.placement import Pending

    key = attempt_key(episode, f'{attempt:032x}')
    result: GuestEndRecovery | GuestLaunchUnrecorded = GuestLaunchUnrecorded()
    launch: GuestLaunchRecovery | None = None
    holders: dict[tuple[str, GuestLaunchHolder], None] = {}
    conflicting_address = False
    conflicting_retirement_proof = False
    mac_ids: set[str] = set()
    invalid_mac_id = False
    recorded = False
    proven = False
    try:
        with target_config.mac_linux_end_proof_journal().open('rb') as journal:
            for line in journal:
                if not line.endswith(b'\n'):
                    continue
                try:
                    row = ledger.mapping(cast(object, json.loads(line)))
                    when = row.get('written_at')
                    if (row.get('attempt') != key or not isinstance(row.get('detail'), str)
                            or not isinstance(when, (int, float))
                            or isinstance(when, bool) or not math.isfinite(when)):
                        continue
                    kind = row.get('result')
                    claim = ledger.text(row, 'claim')
                    if claim_id and claim_id != claim:
                        continue
                    if kind in ('proven', 'not started', 'unproven', 'awaiting arm', 'arm abandoned'):
                        recorded = True
                    if kind in ('proven', 'not started'):
                        if for_alert:
                            return EndProofSaved()
                        proven = True
                    if kind == 'unproven' and 'armed' in row:
                        saved = ledger.mapping(row['armed'])
                        armed = ArmedGuestAttempt(ledger.text(saved, 'attempt'), ledger.text(saved, 'machine_id'),
                            ledger.text(saved, 'boot_id'), ledger.instant(saved, 'deadline_ns'),
                            ledger.text(saved, 'guest_user'), ledger.text(saved, 'checkout'))
                        result = GuestEndRecovery(key, claim, armed)
                        # The gate gives up the attempt when it saves the armed identity for recovery.
                        holders = {entry: None for entry in holders if entry[0] != claim}
                    if kind in ('awaiting arm', 'arm abandoned') and 'holder' in row:
                        saved_holder = ledger.mapping(row['holder'])
                        holder = GuestLaunchHolder(ledger.instant(saved_holder, 'pid'), ledger.text(saved_holder, 'start'))
                        if kind == 'awaiting arm':
                            holders[(claim, holder)] = None
                        else:
                            _ = holders.pop((claim, holder), None)
                    if kind == 'awaiting arm':
                        saved_guest = ledger.mapping(row.get('guest_checkout'))
                        identity = GuestCheckoutIdentity(
                            ledger.text(saved_guest, 'machine_id'), ledger.text(saved_guest, 'path'))
                        mac_uuid = claim_state.mac_machine_id(row.get('mac_hardware_uuid'))
                        if mac_uuid is not None:
                            mac_ids.add(mac_uuid)
                        elif 'mac_hardware_uuid' in row:
                            invalid_mac_id = True
                        process = ManagedGuestProcess.read(row.get('managed_process'))
                        evidence: ManagedGuest | LegacyGuestRetirement | GuestRetirementEvidenceUnavailable
                        if mac_uuid is not None and process is not None:
                            evidence = ManagedGuest(mac_uuid, process)
                        elif (when > 0 and 'managed_process' not in row
                                and (mac_uuid is not None or 'mac_hardware_uuid' not in row)):
                            evidence = LegacyGuestRetirement(LegacyMacIdentityKnown(mac_uuid) if mac_uuid is not None
                                                             else LegacyMacIdentityUnknown())
                        else:
                            evidence = MISSING_MAC_IDENTITY if mac_uuid is None else MISSING_QEMU_IDENTITY
                        recovery = GuestLaunchRecovery(key, claim,
                            (ledger.text(row, 'mac_host'), ledger.text(row, 'guest_host')),
                            ledger.text(row, 'guest_user'), identity, retirement_evidence=evidence,
                            awaiting_arm_at=max(when, launch.awaiting_arm_at if launch is not None else 0))
                        if launch is not None and (launch.ssh_hops, launch.guest_user, launch.checkout) != (
                                recovery.ssh_hops, recovery.guest_user, recovery.checkout):
                            conflicting_address = True
                        if launch is not None and (launch.claim, launch.retirement_evidence) != (claim, evidence):
                            conflicting_retirement_proof = True
                        launch = recovery
                except (ValueError, OverflowError, RecursionError):
                    continue
    except FileNotFoundError:
        pass
    except OSError as error:
        if for_alert or require_holder_ended:
            raise
        return Pending(f'The Mac Linux end proof journal is unavailable: {error}')
    if require_holder_ended and any(holder.may_be_live() for _, holder in holders):
        raise GuestEndRefused(GUEST_HOLDER_LIVE)
    if require_holder_ended and (invalid_mac_id or len(mac_ids) > 1):
        raise GuestEndRefused('The saved Mac hardware UUID is invalid or inconsistent.')
    if conflicting_address:
        return Pending('The Mac Linux guest address changed for this attempt.')
    if conflicting_retirement_proof and launch is not None:
        launch = replace(launch, retirement_evidence=GuestRetirementEvidenceUnavailable(
            'the launch records disagree about the saved Mac or QEMU process identity'))
    if proven:
        if any(holder.may_be_live() for _, holder in holders):
            return Pending('The Mac Linux launch holder can still report the result.')
        return EndProofSaved()
    if isinstance(result, GuestEndRecovery):
        return replace(result, launch=launch if launch is not None and launch.claim == result.claim else None)
    if not recorded:
        return result
    if launch is None:
        return Pending('The Mac Linux recovery record is incomplete.')
    return replace(launch, holders=tuple(holder for _, holder in holders))


@dataclass(frozen=True)
class GuestCleanupAlert:
    detail: str


def guest_cleanup_notice(episode: str, attempt: int) -> EndProofSaved | GuestCleanupAlert:
    """Give the alert detail when the journal has no end proof."""
    recovery = _read_guest_end(episode, attempt, for_alert=True)
    if isinstance(recovery, EndProofSaved):
        return recovery
    launch = recovery.launch if isinstance(recovery, GuestEndRecovery) else recovery
    missing = launch is None or isinstance(launch, GuestLaunchUnrecorded)
    if isinstance(launch, GuestLaunchRecovery):
        evidence = launch.retirement_evidence
        missing = (evidence == MISSING_MAC_IDENTITY or isinstance(evidence, LegacyGuestRetirement)
                   and isinstance(evidence.mac_identity, LegacyMacIdentityUnknown))
    return GuestCleanupAlert(' The Mac hardware UUID is unknown for this route.' if missing else '')


GUEST_CLEANUP_REQUESTER = 'build-queue'


def _guest_cleanup_action_id(key: str) -> str:
    return str(uuid5(NAMESPACE_URL, f'guest-cleanup-{key}'))


def guest_row_id(key: str) -> str:
    """Name one queue attempt in status, alerts, and hand commands."""
    return hashlib.sha256(key.encode()).hexdigest()[:8]


def guest_cleanup_action(key: str, reason: str) -> str:
    """File the hand command once for this attempt and link its action."""
    from scripts.for_you import action

    row_id = guest_row_id(key)
    command = '~/.claude/scripts/lib/py ~/.claude/scripts/build_targets/mac_linux.py end-guest ' + shlex.quote(row_id)
    _ = action.ActionStore().add(title=f'End Mac Linux guest row {row_id}', command=command,
        machine=store.host_name(), cwd=str(Path.home()), requested_by=GUEST_CLEANUP_REQUESTER, reason=reason,
        waits='The Mac Linux guest slot', concerns='Mac Linux', dedupe_key=f'guest-cleanup-{key}',
        key=_guest_cleanup_action_id(key), completion='automatic')
    return action.card_url()


def complete_guest_cleanup_action(key: str) -> bool:
    """Complete the exact action after the queue saves slot closure."""
    from scripts.for_you import action

    try:
        actions = action.ActionStore()
        record = actions.get(_guest_cleanup_action_id(key))
        if (record.status == 'open' and record.completion == 'automatic'
                and record.requested_by == GUEST_CLEANUP_REQUESTER and record.dedupe_key == f'guest-cleanup-{key}'):
            _ = actions.mark_done(record.key, evidence='The queue released this Mac Linux guest slot.')
    except action.ActionNotFound:
        return True
    except (OSError, ValueError):
        return False
    return True


def settlement(episode: str, attempt: int, *, legacy_holder_ended: bool = False) -> Settled | Pending:
    """Read the proof or use the queue's holder check for a legacy attempt."""
    from scripts.build_queue.placement import Pending, Settled

    result = _read_guest_end(episode, attempt)
    if isinstance(result, EndProofSaved):
        return Settled()
    if isinstance(result, GuestLaunchUnrecorded):
        return Settled() if legacy_holder_ended else Pending('The legacy Mac Linux launch holder can still be live.')
    if isinstance(result, (GuestEndRecovery, GuestLaunchRecovery)):
        return Pending('The Mac Linux guest end remains unproven')
    return result


def _prove_guest_end_by_hand(launch: GuestLaunchRecovery) -> bool:
    """Check the saved route and return whether proof relies on the user's Mac check."""
    evidence = launch.retirement_evidence
    if isinstance(evidence, GuestRetirementEvidenceUnavailable):
        raise GuestEndRefused(f'Cannot prove the guest ended because {evidence.reason}.')
    shell = MANAGED_GUEST_PROCESS + '''\
TZ=UTC0
export TZ
hardware=$(mac_hardware_uuid) || exit 1
processes=$(/bin/ps -axww -o pid=,lstart=,args=) || exit 1
printf 'mac %s\\n' "$hardware"
printf '%s\\n' "$processes" | /usr/bin/awk '
    $7 ~ /(^|\\/)qemu-system-[[:alnum:]_-]+$/ { print $1, $2, $3, $4, $5, $6 }'
'''
    unavailable = 'Cannot read QEMU processes on the Mac for this guest row.'
    try:
        limit = target_config.unreachable_wait_seconds(conf.read('build_targets'))
        reply = run_guest_ssh(_mac_guest_command(launch.ssh_hops[0], shell), min(GUEST_CLEANUP_TIMEOUT_SECONDS, limit))
    except (GuestUnavailable, OSError, ValueError, subprocess.SubprocessError) as error:
        raise GuestEndRefused(unavailable) from error
    header, _, processes = reply.stdout.partition('\n')
    mac_uuid = claim_state.mac_machine_id(header.removeprefix('mac ')) if header.startswith('mac ') else None
    if reply.returncode != 0 or mac_uuid is None or not reply.stdout.endswith('\n'):
        raise GuestEndRefused(unavailable)
    expected_mac = (evidence.mac_hardware_uuid if isinstance(evidence, ManagedGuest)
                    else evidence.mac_identity.hardware_uuid if isinstance(evidence.mac_identity, LegacyMacIdentityKnown)
                    else None)
    if expected_mac is not None and mac_uuid != expected_mac:
        raise GuestEndRefused('The Mac hardware UUID differs from the saved UUID.')
    for line in processes.splitlines():
        process = ManagedGuestProcess.read(line)
        if process is None:
            raise GuestEndRefused(unavailable)
        if isinstance(evidence, ManagedGuest):
            if process == evidence.process:
                raise GuestEndRefused('The saved QEMU process still runs on the Mac.')
        elif process.started_at <= launch.awaiting_arm_at:
            raise GuestEndRefused('A QEMU process that started at or before the arm time still runs on the Mac.')
    return isinstance(evidence, LegacyGuestRetirement) and isinstance(evidence.mac_identity, LegacyMacIdentityUnknown)


@dataclass(frozen=True)
class SavedGuestAttempt:
    attempt: admission_records.SavedPlacementAssignment
    holds_slot: bool


def end_guest(row_id: str) -> int:
    """Save hand proof for the unique held guest with this short ID."""
    from scripts.build_queue.placement import (
        ClaimHolderIdentity, DispatchPathPending, ProviderClaimReference, TerminalAttemptReport, scaler_attempt_number,
    )
    service = import_module('scripts.build_queue.admission_service')
    saved_guest_attempts = cast(Callable[[Path], tuple[SavedGuestAttempt, ...]],
                                getattr(service, 'saved_guest_attempts'))

    def find_guest() -> admission_records.SavedPlacementAssignment:
        try:
            attempts = saved_guest_attempts(store.root() / 'admission')
        except FileNotFoundError:
            attempts = ()
        # After pruning, an old row ID can select a held attempt through a 32-bit collision.
        # The command still requires end proof for the selected attempt.
        matches = [row for row in attempts if guest_row_id(execution_identity.attempt_key(
            row.attempt.assignment.episode, row.attempt.assignment.attempt)) == row_id]
        if len(matches) > 1:
            raise GuestEndRefused('More than one Mac Linux guest attempt has that row ID.')
        if not matches or not matches[0].holds_slot:
            raise GuestEndRefused('No held Mac Linux guest has that row ID.')
        return matches[0].attempt

    relies_on_mac_check = False
    try:
        if re.fullmatch(r'[0-9a-f]{8}', row_id) is None:
            raise GuestEndRefused('Use the eight-character Mac Linux row ID.')
        saved = find_guest()
        assignment = saved.assignment
        claim = saved.provider
        if (not isinstance(claim, ProviderClaimReference)
                or (claim.episode, claim.attempt) != (assignment.episode, assignment.attempt)):
            raise GuestEndRefused('The Mac Linux guest row has no exact claim.')
        attempt = scaler_attempt_number(assignment.attempt)

        def read_launch() -> GuestLaunchRecovery | EndProofSaved:
            host = store.host_name()
            holder = saved.holder
            if isinstance(holder, ClaimHolderIdentity) and (
                    holder.host != host or GuestLaunchHolder(holder.pid, holder.start_time).may_be_live()):
                raise GuestEndRefused(GUEST_HOLDER_LIVE)
            owner = assignment.owner
            report = saved.terminal_report
            pending = isinstance(report, TerminalAttemptReport) and isinstance(report.path, DispatchPathPending)
            if (not pending or not isinstance(holder, ClaimHolderIdentity)) and (
                    owner.host != host or GuestLaunchHolder(owner.pid, owner.start_time).may_be_live()):
                raise GuestEndRefused(GUEST_HOLDER_LIVE)
            recovery = _read_guest_end(assignment.episode, attempt, require_holder_ended=True, claim_id=claim.claim_id)
            if isinstance(recovery, EndProofSaved):
                return recovery
            launch = recovery.launch if isinstance(recovery, GuestEndRecovery) else recovery
            if (not isinstance(launch, GuestLaunchRecovery) or (
                    isinstance(launch.retirement_evidence, LegacyGuestRetirement) and launch.awaiting_arm_at <= 0)):
                raise GuestEndRefused('The Mac Linux guest row has no saved Mac route or arm time.')
            return launch

        def check() -> None:
            if find_guest() != saved or read_launch() != launch:
                raise GuestEndRefused('The Mac Linux guest row changed. Try again.')

        launch = read_launch()
        if isinstance(launch, GuestLaunchRecovery):
            relies_on_mac_check = _prove_guest_end_by_hand(launch)
            _write_guest_end(execution_identity.attempt_key(assignment.episode, assignment.attempt), claim.claim_id,
                             GuestEndProven(), 'The user ended the guest row by hand.', check=check)
    except GuestEndRefused as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, ValueError, RecursionError):
        print('Cannot read the Mac Linux guest row or save its end proof.', file=sys.stderr)
        return 1
    try:
        paths = claim_state.StatePaths(target_config.ssh_target_state_directory(TARGET), TARGET, platform='linux')
        identity = claim_state.ClaimIdentity(claim.claim_id, claim.episode, claim.attempt)
        held = [row.attempt for row in saved_guest_attempts(store.root() / 'admission') if row.holds_slot]
        if not held:
            status = 'The Mac Linux guest slot is free.'
        elif all(row.assignment != assignment for row in held):
            status = 'Another attempt holds the Mac Linux guest slot.'
        elif claim_state.pending_start_exists(paths, identity):
            status = 'The Mac Linux guest slot is held by a pending start marker.'
        else:
            status = 'The queue still holds the Mac Linux guest slot for this attempt.'
    except (OSError, ValueError, RecursionError):
        status = 'Cannot confirm the Mac Linux guest slot state.'
    if relies_on_mac_check:
        print('The end proof rests on your check because this row has no saved Mac identity.')
    print(f'End proof saved. {status}')
    return 0


def _warn_guest_reconcile(unit: str, detail: str, *, reason: str | None = None) -> None:
    """Record each reason once per attempt across service starts."""
    try:
        message = ' '.join(detail.split())
        warning_reason = message if reason is None else ' '.join(reason.split())
        reason_key = hashlib.sha256(warning_reason.encode(errors='surrogatepass')).hexdigest()
        folder = target_config.mac_linux_end_proof_journal().parent / 'end-proof-warnings'
        folder.mkdir(parents=True, exist_ok=True)
        marker = folder / f'{unit}-{reason_key}'
        os.close(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        print('Mac Linux guest reconcile failed: ' + message, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def _guest_reconcile_unit(episode: str, attempt: int) -> str:
    from scripts.build_queue.execution_identity import attempt_key

    key = attempt_key(episode, f'{attempt:032x}')
    return 'mac-linux-reconcile-' + hashlib.sha256(key.encode()).hexdigest()


def reconcile_unproven(episode: str, attempt: int) -> bool:
    """Try to submit recovery without waiting for SSH."""
    unit = _guest_reconcile_unit(episode, attempt)
    try:
        if not _guest_recovery_ready(_read_guest_end(episode, attempt)):
            return False
        from scripts.aws_target import cloud_gate

        overrides = [f'--setenv={key}={os.environ[key]}'
                     for key in ('CONF_DIR', 'PATH') if key in os.environ]
        if 'BUILD_TARGETS_STATE_DIR' in os.environ:
            overrides.append(f'--setenv=BUILD_TARGETS_STATE_DIR={target_config.build_targets_state_root()}')
        command = ['systemd-run', '--user', '--no-block', '--collect', '--unit=' + unit,
                   '--property=UMask=0077', '--working-directory=' + str(Path(__file__).resolve().parents[2]),
                   *overrides, sys.executable, '-m', 'scripts.build_targets.mac_linux',
                   '--reconcile-end', episode, str(attempt)]
        if _guest_recovery_ready(_read_guest_end(episode, attempt)):
            cloud_gate.start_reconcile_service(command, SSH_CONNECT_TIMEOUT_SECONDS)
            return True
        return False
    except Exception as error:
        duplicate = (f'Failed to start transient service unit: Unit {unit}.service '
                     'was already loaded or has a fragment file.')
        if not isinstance(error, OSError) or str(error) != duplicate:
            _warn_guest_reconcile(unit, str(error) or type(error).__name__)
        return False


def _guest_recovery_ready(recovery: EndProofSaved | Pending | GuestEndRecovery | GuestLaunchRecovery | GuestLaunchUnrecorded) -> bool:
    if isinstance(recovery, GuestLaunchRecovery):
        return not any(holder.may_be_live() for holder in recovery.holders)
    return isinstance(recovery, GuestEndRecovery)


def reconcile_guest_end(episode: str, attempt: int) -> None:
    """Use the saved guest identity to prove the attempt ended or never started."""
    unit = _guest_reconcile_unit(episode, attempt)
    try:
        recovery = _read_guest_end(episode, attempt)
        if isinstance(recovery, GuestEndRecovery):
            proof = prove_kept_guest_end(recovery.armed)
            detail = 'The guest confirmed the run ended'
            launch = recovery.launch
            if launch is not None and (launch.guest_user, launch.checkout) != (
                    recovery.armed.guest_user, GuestCheckoutIdentity(recovery.armed.machine_id, recovery.armed.checkout)):
                launch = None
        elif isinstance(recovery, GuestLaunchRecovery):
            if not _guest_recovery_ready(recovery):
                return
            settings = read_settings(conf.read('build_targets'))
            if (settings.ssh_hops, settings.guest_user) != (recovery.ssh_hops, recovery.guest_user):
                _warn_guest_reconcile(unit, 'The Mac Linux guest address changed for this attempt.')
                return
            settings = replace(settings, checkout_identity=recovery.checkout)
            proof = recover_guest_launch(settings, _placed_guest_attempt(recovery.key))
            detail = ('The guest refused the attempt before it armed' if isinstance(proof, GuestNotStartedProven)
                      else 'The guest ended the armed attempt')
            launch = recovery
        else:
            return
        if isinstance(proof, GuestEndDifferentMachine):
            evidence = launch.retirement_evidence if launch is not None else MISSING_MAC_IDENTITY
            if (launch is not None and not isinstance(evidence, GuestRetirementEvidenceUnavailable)
                    and managed_guest_replaced(launch, evidence)):
                proof = GuestEndProven()
                detail = 'The Mac VM manager confirmed that the original guest retired'
            elif not isinstance(evidence, ManagedGuest):
                missing = evidence.missing_identity if isinstance(evidence, LegacyGuestRetirement) else evidence
                warning = f'{proof.detail} The slot stays held because {missing.reason}.'
                if (isinstance(evidence, LegacyGuestRetirement)
                        and isinstance(evidence.mac_identity, LegacyMacIdentityKnown)):
                    warning += ' The VM manager did not prove that QEMU started after the arm row.'
                _warn_guest_reconcile(unit, warning, reason=missing.reason)
                return
        if isinstance(proof, GuestEndPending):
            _warn_guest_reconcile(unit, proof.detail)
            return
        _write_guest_end(recovery.key, recovery.claim, proof, detail)
    except Exception as error:
        _warn_guest_reconcile(unit, str(error) or type(error).__name__)


def settle_guest_dispatch(dispatch: GuestGateDispatch, result: AttemptCompleted | NoTerminalReport) -> None:
    """Report the verdict with the saved cleanup state."""
    from scripts.build_queue import admission_client, admission_protocol as wire, execution_identity, placement
    from scripts.build_queue import admission_wire as status_wire

    if dispatch.end_unproven is None:
        try:
            _append_guest_end(dispatch, GuestEndProven(), 'The guest confirmed the run ended')
        except (OSError, ValueError) as error:
            with suppress(OSError, ValueError):
                print(f'Mac Linux guest settlement report failed: {error}', file=sys.stderr, flush=True)
            return
        path = placement.DispatchPathSettled()
    else:
        path = placement.DispatchPathPending(str(dispatch.end_unproven))

    started = dispatch.started
    if started is None or isinstance(result, placement.NoTerminalReport):
        return
    dispatch.folder_start_reports.close()
    assignment = dispatch.assignment
    try:
        execution = guest_start_execution(started, assignment.attempt, dispatch.start_folder_payload)
    except ValueError:
        execution = execution_identity.CloudExecution(TARGET, started.boot_id, started.machine_id, assignment.attempt)

    def send(deadline: float, timeout: float) -> None:
        request = wire.ExecutionReport(admission_client.request_id(), assignment, dispatch.claim,
            execution_identity.ObservedExecution(execution), result, path,
            code_version=admission_client.LOADED_ADMISSION_CODE_VERSION)
        reply = send_guest_execution(request, deadline=deadline, timeout=timeout)
        if (reply.assignment != assignment or reply.reason
                or not isinstance(reply.permission, placement.PermissionConsumed)
                or not (isinstance(reply.state, placement.CurrentAssignment)
                        or reply.state == placement.ClosedAssignment('completed'))):
            raise wire.AdmissionUnavailable(reply.reason or 'the queue did not accept the guest end report')
        if isinstance(reply.state, placement.CurrentAssignment):
            query = status_wire.PlacementStatusRequest(assignment.episode, assignment.attempt, include_permission=True,
                                                      code_version=admission_client.LOADED_ADMISSION_CODE_VERSION)
            response = _guest_queue_query(query, deadline=deadline, timeout=timeout)
            if (not isinstance(response, status_wire.PlacementStatusReply)
                    or not isinstance(saved := response.status, status_wire.KnownPlacementStatus)
                    or saved.assignment != assignment or saved.claim != dispatch.claim
                    or not isinstance(saved.permission, placement.PermissionConsumed)
                    or not isinstance(saved.report, placement.TerminalAttemptReport) or saved.report.outcome != result):
                raise wire.AdmissionUnavailable('the queue did not save the guest completion')

    def warn(reason: str) -> None:
        with suppress(OSError, ValueError):
            _report_warning(f'Mac Linux guest completion report failed: {reason}')

    with ExitStack() as reports:
        _start_guest_queue_report(send, math.inf, reports, warn)


def save_guest_no_start(dispatch: GuestGateDispatch) -> None:
    """Save proof that the guest received no arm command."""
    try:
        _append_guest_end(dispatch, GuestNotStartedProven(), 'The guest received no arm command')
    except (OSError, ValueError) as error:
        print(f'Mac Linux guest settlement report failed: {error}', file=sys.stderr, flush=True)


def _report_warning(line: str) -> None:
    """Write a report thread's warning line and its newline in one write.

    With PYTHONUNBUFFERED, print writes the text and the newline apart, so a line from another thread on a
    shared pipe can land between them.
    """
    _ = sys.stderr.write(line + '\n')
    _ = sys.stderr.flush()


def warn_guest_report(reason: str) -> None:
    _report_warning(f'Mac Linux guest queue report failed: {reason}')


def start_guest_report(armed: ArmedGuestAttempt, dispatch: GuestGateDispatch, transfer_deadline: float,
                       reports: ExitStack, *, folder_payload: bytes = b"") -> None:
    def send(deadline: float, timeout: float) -> None:
        report_guest_start(armed, dispatch, deadline=deadline, timeout=timeout, folder_payload=folder_payload)

    # Collect the Folder report after the stream ends and before the completion report.
    _start_guest_queue_report(send, transfer_deadline, dispatch.folder_start_reports if folder_payload else reports,
                              warn_guest_report, collect_in_background=bool(folder_payload))


def _start_guest_queue_report(send: Callable[[float, float], None], deadline_limit: float,
                              reports: ExitStack, warn: Callable[[str], None], *,
                              collect_in_background: bool = False) -> None:
    """Read the timeout before starting the report worker. Bound both waits."""
    started = monotonic()
    preparation_deadline = min(deadline_limit, started + SSH_CONNECT_TIMEOUT_SECONDS)
    ready: Future[Callable[[], None]] = Future()

    def prepare() -> None:
        try:
            with conf.diagnostics(report=False):
                timeout = conf.read('build_admission').number('query_timeout_seconds')
            deadline = min(deadline_limit, started + timeout)
            dispatch_deadline = min(preparation_deadline, deadline)
            if monotonic() >= dispatch_deadline:
                raise TimeoutError('the queue report deadline expired during configuration')
            result: Future[None] = Future()

            def report() -> None:
                try:
                    if monotonic() >= dispatch_deadline:
                        raise TimeoutError(f'no answer in {timeout:g} s')
                    send(deadline, timeout)
                    if monotonic() >= deadline:
                        raise TimeoutError(f'no answer in {timeout:g} s')
                except Exception as error:
                    result.set_exception(error)
                else:
                    result.set_result(None)

            worker = Thread(target=report, daemon=True)
            worker.start()
        except Exception as error:
            ready.set_exception(error)
            return

        def collect_report() -> None:
            worker.join(timeout=max(0.0, deadline - monotonic()))
            if not result.done():
                raise TimeoutError(f'no answer in {timeout:g} s')
            result.result()

        ready.set_result(collect_report)

    try:
        preparation = Thread(target=prepare, daemon=True)
        preparation.start()
    except RuntimeError as error:
        warn(str(error))
        return

    def collect() -> None:
        preparation.join(timeout=max(0.0, preparation_deadline - monotonic()))
        if not ready.done():
            warn('the queue report configuration read timed out')
            return
        try:
            ready.result()()
        except Exception as error:
            warn(str(error) or type(error).__name__)

    if collect_in_background:
        # Keep the process alive until collection finishes or reaches its deadline.
        try:
            collector = Thread(target=collect, daemon=False)
            collector.start()
        except RuntimeError as error:
            warn(str(error))
        else:
            _ = reports.callback(collector.join)
    else:
        _ = reports.callback(collect)


def ssh_connect_timeout(remaining: float) -> int:
    # OpenSSH uses whole seconds. Use one second for the outer hop when the local deadline is shorter.
    return max(1, min(SSH_CONNECT_TIMEOUT_SECONDS, int(remaining)))


def read_mac_gate_load(at: float) -> MacLoadReading | MacLoadAbsent:
    """Use the saved Mac reading and its existing freshness limit."""
    try:
        saved = machine_facts.read_facts(machine_facts.state_path())
    except (OverflowError, RuntimeError):
        saved = machine_facts.FactsUnread.VALUE
    if isinstance(saved, machine_facts.FactsUnread):
        return {'state': 'absent', 'reason': 'The machine facts file is missing or invalid.'}
    written = saved['written']
    if at - written > machine_facts.STALE_SECONDS:
        return {'state': 'absent', 'reason': 'The machine facts reading is stale.'}
    mac = saved['machines'].get('mac')
    if mac is None or mac['state'] != 'read' or mac['load'] is None or mac['cpus'] is None:
        return {'state': 'absent', 'reason': 'The Mac load or CPU count is unavailable.'}
    return {'state': 'read', 'load': mac['load'], 'cpus': mac['cpus'], 'written': written}


class GuestUseRecord(TypedDict):
    vcpus: int
    used: int | None
    pid: int


def guest_used_bytes() -> int | None:
    """Return the memory in use on the guest: MemTotal minus MemAvailable."""
    try:
        fields = dict(line.split(':', 1) for line in Path('/proc/meminfo').read_text(encoding='ascii').splitlines())
        return (int(fields['MemTotal'].split()[0]) - int(fields['MemAvailable'].split()[0])) * 1024
    except (OSError, KeyError, ValueError, IndexError):
        return None


def publish_guest_use(sidecar: Path, attempt: str, record: object) -> None:
    """Publish the use record for this guest attempt."""
    from scripts.build_queue import remote_use

    if not isinstance(record, dict):
        return
    fields = cast(dict[str, object], record)
    vcpus, used, pid = (positive_count(fields.get(name)) for name in ('vcpus', 'used', 'pid'))
    admission_records.publish_guest_use(sidecar, attempt, remote_use.RemoteUse(
        remote_use.UnknownVcpus() if vcpus is None else vcpus,
        remote_use.UnknownUse() if used is None else used,
        remote_use.PidNotReported() if pid is None else pid, time()))


def positive_count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def sample_guest_gate() -> GuestGateSample:
    at = time()
    return GuestGateSample(at, read_mac_gate_load(at))


def communicate_guest_bundle(stream: subprocess.Popen[bytes], bootstrap: bytes, timeout: int,
                             armed: ArmedGuestAttempt, dispatch: GuestGateDispatch,
                             reports: ExitStack, *, connect_deadline: float = math.inf) -> tuple[bytes, bytes]:
    """Transfer the bootstrap and read the reply, progress records, and diagnostics."""
    from scripts.aws_target import cloud_gate
    from scripts.build_queue import progress_profile

    assert stream.stdin is not None and stream.stdout is not None and stream.stderr is not None
    stream_input = stream.stdin
    payload = bootstrap
    connected = connect_deadline == math.inf
    budget_sent = connected
    deadline = monotonic() + timeout if connected else connect_deadline
    mac_ready_line = bytearray(INNER_CONNECT_READY.encode())
    accepted_line = f'{GUEST_ACCEPTED} {armed.attempt}'.encode()
    start_line = run_start_line(armed.attempt).encode()
    progress_prefix = GUEST_PROGRESS.encode()
    report_prefix = GUEST_REPORT.encode()
    memory_prefix = GUEST_MEMORY.encode()
    sidecar = os.environ.get('BUILDLOG_PLACEMENT_SIDECAR', '')
    stdout, stderr = bytearray(), bytearray()
    reply_line = bytearray()
    progress = cloud_gate.ModuleProgress()
    dispatch.module_progress = progress
    last_counter: progress_profile.ProgressCounter | progress_profile.NoCounter = progress_profile.NoCounter()
    start_sample: GuestGateSample | None = None

    def observe_guest(line: bytes) -> GuestGateSample | None:
        nonlocal connected, deadline, payload
        line = line.rstrip(b'\r')
        if not connected and budget_sent and line == accepted_line:
            now = monotonic()
            if now < deadline:
                connected = True
                deadline = now + timeout
                payload = b'\n' + bootstrap
                if not stream_input.closed:
                    _ = ready.register(input_fd, EVENT_WRITE)
        if not connected or (line != start_line and not line.startswith(start_line + b' ')):
            return None
        dispatch.started = armed
        dispatch.start_folder_payload = line[len(start_line) + 1:]
        sample = sample_guest_gate()
        start_guest_report(armed, dispatch, deadline, reports, folder_payload=dispatch.start_folder_payload)
        return sample

    def read_reply(data: bytes) -> None:
        nonlocal last_counter
        *lines, tail = data.split(b'\n')
        for line in lines:
            reply_line.extend(line)
            if not budget_sent and reply_line == mac_ready_line:
                if input_fd not in ready.get_map():
                    _ = ready.register(input_fd, EVENT_WRITE)
            elif reply_line.startswith(report_prefix):
                try:
                    record = cast(object, json.loads(reply_line[len(report_prefix):]))
                except (ValueError, RecursionError):
                    pass
                else:
                    if isinstance(record, str):
                        print(record, end='', flush=True)
            elif reply_line.startswith(memory_prefix):
                if connected and sidecar:
                    with suppress(OSError, ValueError, TypeError, RecursionError, OverflowError):
                        received_at = time()
                        report = admission_records.parse_guest_memory_report(reply_line[len(memory_prefix):])
                        if report['attempt'] == armed.attempt and report['resident_bytes'] >= 0:
                            sample = admission_records.GuestMemorySample(**report, read_at=received_at)
                            sample['attempt'] = dispatch.assignment.attempt
                            atomic_file.atomic_sample(admission_records.guest_memory_path(Path(sidecar)), json.dumps(sample))
            elif not reply_line.startswith(progress_prefix):
                stdout.extend(reply_line)
                stdout.append(10)
            else:
                with suppress(ValueError, RecursionError):
                    record = cast(object, json.loads(reply_line[len(progress_prefix):]))
                    if isinstance(record, str):
                        progress.observe(record)
                        with suppress(OSError):
                            print(GUEST_LOG_PREFIX + ' '.join(record.splitlines()), flush=True)
                    if sidecar:
                        with suppress(OSError, ValueError, RecursionError):
                            if isinstance(record, str):
                                counter = progress.counter()
                                if isinstance(counter, progress_profile.ProgressCounter) and counter != last_counter:
                                    progress_profile.publish_counter(Path(sidecar), counter)
                                    last_counter = counter
                            elif connected and isinstance(record, dict):
                                publish_guest_use(Path(sidecar), dispatch.assignment.attempt,
                                                  cast(dict[str, object], record).get('use'))
            reply_line.clear()
        reply_line.extend(tail)

    input_fd, output_fd, error_fd = stream_input.fileno(), stream.stdout.fileno(), stream.stderr.fileno()
    sent = parsed = 0
    try:
        with DefaultSelector() as ready:
            if connected:
                if bootstrap:
                    _ = ready.register(input_fd, EVENT_WRITE)
                else:
                    stream_input.close()
            _ = ready.register(output_fd, EVENT_READ)
            _ = ready.register(error_fd, EVENT_READ)
            while ready.get_map():
                left = deadline - monotonic()
                if left <= 0:
                    raise subprocess.TimeoutExpired(stream.args, timeout)
                for key, _events in ready.select(left):
                    if key.fd == input_fd:
                        if not budget_sent:
                            remaining = deadline - monotonic()
                            if remaining <= 0:
                                raise subprocess.TimeoutExpired(stream.args, timeout)
                            if remaining < 1:
                                raise GuestTookNoRun('Less than one second remains for the guest SSH connection.')
                            try:
                                _ = os.write(input_fd, f'{ssh_connect_timeout(remaining)}\n'.encode())
                            except BrokenPipeError:
                                stream_input.close()
                            budget_sent = True
                            _ = ready.unregister(input_fd)
                            continue
                        try:
                            sent += os.write(input_fd, payload[sent:sent + PIPE_BUF])
                        except BrokenPipeError:
                            sent = len(payload)
                        if sent == len(payload):
                            _ = ready.unregister(input_fd)
                            stream_input.close()
                        continue
                    data = os.read(key.fd, 65536)
                    if not data:
                        _ = ready.unregister(key.fd)
                        if key.fd == error_fd and start_sample is None and parsed < len(stderr):
                            start_sample = observe_guest(bytes(stderr[parsed:]))
                    elif key.fd == output_fd:
                        read_reply(data)
                    else:
                        offset = len(stderr)
                        stderr.extend(data)
                        while start_sample is None and (line_end := stderr.find(b'\n', offset)) >= 0:
                            start_sample = observe_guest(bytes(stderr[parsed:line_end]))
                            parsed = offset = line_end + 1
        _ = stream.wait(timeout=max(0, deadline - monotonic()))
    except subprocess.TimeoutExpired as error:
        error.stdout = bytes(stdout + reply_line)
        error.stderr = bytes(stderr)
        if not connected:
            detail = stream_diagnostic(bytes(stderr))
            raise GuestTookNoRun(f'The guest SSH connect deadline expired before command acceptance: {detail}') from error
        raise
    if start_sample is not None:
        dispatch.samples = GuestGateSamples(start_sample, sample_guest_gate())
    if reply_line.startswith(report_prefix):
        reply_line.clear()
    return bytes(stdout + reply_line), bytes(stderr)


def stream_guest_bundle(repo: Path, command: list[str], bootstrap: bytes, timeout: int,
                        link: int, armed: ArmedGuestAttempt, dispatch: GuestGateDispatch, *,
                        connect_deadline: float = math.inf) -> subprocess.CompletedProcess[bytes]:
    if monotonic() >= connect_deadline:
        raise GuestConnectAttemptsFailed('the guest connect deadline expired before SSH')
    with (ExitStack() as reports,
          subprocess.Popen(command, cwd=repo, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, start_new_session=True, pass_fds=(link,),
                           env=guest_ssh_environment()) as stream):
        try:
            output, errors = communicate_guest_bundle(stream, bootstrap, timeout, armed, dispatch, reports,
                                                       connect_deadline=connect_deadline)
        except BaseException as error:
            stop_ssh_process(stream)
            if isinstance(error, subprocess.TimeoutExpired):
                stderr = error.stderr if isinstance(error.stderr, bytes) else b''
                detail = f'SSH or guest run exceeded {timeout} seconds: {stream_diagnostic(stderr)}'
                raise guest_failure(dispatch.started == armed, detail) from error
            raise
    return subprocess.CompletedProcess(command, stream.returncode, output, errors)


def bundle_send(repo: Path, source: CheckoutSource, bundle: FullBundle | DeltaBundle, prefix: str) -> BundleSend:
    if isinstance(bundle, DeltaBundle):
        return BundleSend(bundle.base, empty_delta_header(repo, source, bundle, prefix), BundleForm.DELTA, BundleReason.DELTA)
    return BundleSend('', '', BundleForm.FIRST, bundle.reason)


def stream_arguments(settings: GuestSettings, shell: str, prefix: str, send: BundleSend, *,
                     count: bool, link: int, connect_timeout: int = SSH_CONNECT_TIMEOUT_SECONDS) -> list[str]:
    """Send the bootstrap and bundle, then hold the link."""
    command = settings.command(shell, diagnose_connect=count, budget_inner_connect=count,
                               connect_timeout=connect_timeout)
    return ['bash', '-o', 'pipefail', '-c', STREAM_SOURCE, TARGET, prefix, send.base, send.header,
            'count' if count else '', str(link), *command]


def run_remote(repo: Path, settings: GuestSettings, source: CandidateSource, request: GuestRequest,
               prefix: str, bundle: FullBundle | DeltaBundle, dispatch: GuestGateDispatch) -> MacLinuxGateRun:
    bootstrap = runner_bootstrap({**request, 'item': dispatch.item.payload()})
    send = bundle_send(repo, source, bundle, prefix)
    armed: ArmedGuestAttempt | None = None
    end: GuestEndWait | None = None
    stream: subprocess.CompletedProcess[bytes] | None = None
    verdict: MacLinuxGateRun | MissingGuestVerdict | MalformedGuestVerdict = MissingGuestVerdict()
    transfer_allows_outage = True
    cleanup_failed_locally = False
    first_error: BaseException | None = None
    connection_wait: eligibility.MacOutageWindow | None = None
    refusals: list[eligibility.MacOutageWindow] = []

    def record_refusal() -> None:
        if not refusals:
            refusals.append(eligibility.mac_outage_window(settings.unreachable_wait_seconds, time(), monotonic()))

    while True:
        try:
            # Protect the error handler and the jump to the next attempt.
            while True:
                # Keep the jump target inside the outer try.
                if end is not None and end.proven:
                    break
                try:
                    if armed is None:
                        prior_arm, prior_settlement = dispatch.arm_requested, dispatch.settled
                        try:
                            dispatch.arm_requested = True
                            dispatch.settled = False
                            armed = arm_guest(settings, request['attempt'])
                        except (GuestArmNotSent, GuestConnectAttemptsFailed) as error:
                            dispatch.arm_requested, dispatch.settled = prior_arm, prior_settlement
                            raise GuestTookNoRun(f'the gate could not send the arm request: {error}') from error
                        except (GuestUnavailable, OSError, subprocess.SubprocessError) as error:
                            raise GuestTookNoRun(f'the guest did not arm the run: {error}') from error
                        armed_for_stream = armed
                        with guest_link() as link:
                            acceptance = shlex.quote(f'{GUEST_ACCEPTED} {armed.attempt}')
                            shell = f"printf '%s\\n' {acceptance} >&2\n"
                            shell += run_shell(settings, source, len(bootstrap), armed)
                            connection_wait = eligibility.mac_outage_window(settings.unreachable_wait_seconds,
                                                                            time(), monotonic())
                            connect_deadline = connection_wait.deadline

                            def send_stream(remaining: float) -> subprocess.CompletedProcess[bytes]:
                                arguments = stream_arguments(
                                    settings, shell, prefix, send, count=True, link=link,
                                    connect_timeout=ssh_connect_timeout(remaining))
                                return stream_guest_bundle(
                                    repo, arguments, bootstrap, settings.transfer_timeout_seconds, link,
                                    armed_for_stream, dispatch, connect_deadline=connect_deadline)

                            stream = retry_guest_connect(send_stream, connect_deadline,
                                                         attempt_limit=settings.connect_attempt_limit,
                                                         bundle_stream=True, on_refusal=record_refusal)
                    if end is None:
                        end = GuestEndWait(settings, armed)
                        cause = first_error.__cause__ if first_error is not None else None
                        transfer_allows_outage = (first_error is None or isinstance(first_error, GuestConnectAttemptsFailed)
                                                  or isinstance(cause, subprocess.TimeoutExpired))
                        observed = stream
                        if observed is None and isinstance(cause, subprocess.TimeoutExpired):
                            observed = subprocess.CompletedProcess([], 1,
                                cause.stdout if isinstance(cause.stdout, bytes) else b'',
                                cause.stderr if isinstance(cause.stderr, bytes) else b'')
                        if observed is not None:
                            verdict = validated_stream_verdict(observed, request, source, send, len(bootstrap),
                                                               tests_started=dispatch.started == armed)
                        diagnostics = observed.stderr.decode(errors='replace').splitlines() if observed is not None else []
                        accepted = dispatch.started == armed or f'{GUEST_ACCEPTED} {armed.attempt}' in diagnostics
                        transport_failed = (stream is not None and stream.returncode == 255
                                            and any(map(eligibility.ssh_transport_failed, diagnostics)))
                        if any(map(eligibility.ssh_local_error, diagnostics)) or (
                                stream is not None and stream.returncode and not accepted and not transport_failed):
                            transfer_allows_outage = False
                        elif refusals and not accepted:
                            end.outage, = refusals
                        elif transport_failed:
                            keepalive = any(map(eligibility.ssh_keepalive_expired, diagnostics))
                            end.outage = eligibility.mac_outage_window(settings.unreachable_wait_seconds,
                                time(), monotonic(), keepalive_expired=keepalive)
                        elif (connection_wait is not None and isinstance(first_error, GuestTookNoRun)
                              and isinstance(cause, subprocess.TimeoutExpired)):
                            end.deadline = connection_wait.deadline
                    end.run()
                    break
                except BaseException as error:
                    if armed is None:
                        raise
                    if end is not None:
                        cleanup_failed_locally = True
                    # Report the first interrupt even if the transfer failed before it.
                    first_error = first_raised(first_error, error)
            break
        except BaseException as error:
            if armed is None:
                # The route can send a run only after the guest confirms the arm.
                raise
            first_error = first_raised(first_error, error)

    assert end is not None
    if end.proven:
        dispatch.settled = True
    progress = dispatch.module_progress
    if (isinstance(first_error, (KeyboardInterrupt, SystemExit)) and request.get('named_modules')
            and (dispatch.started == armed or (progress is not None and progress.finished))):
        # Only a module that failed before the cancel voids its passes; a cancelled module proves nothing.
        failed = progress.failed if progress is not None else set[str]()
        with cancellation.defer_cleanup_signals():
            gate_record.write_pass_invalidations(
                (suite, name) for _, suite, name in (path.split('/', 2) for path in source.modules)
                if f'{suite}/{name}' in failed)
    if isinstance(verdict, MacLinuxGateRun) and (first_error is None or isinstance(first_error, Exception)):
        if not end.proven:
            dispatch.end_unproven = end.unreachable()
        return verdict
    if not end.proven:
        retry_before_settlement = (dispatch.started is None
            and (stream is None or run_start_line(request['attempt']).encode() not in stream.stderr.splitlines())
            and (first_error is None or isinstance(first_error, GuestTookNoRun | GuestNotLocked)))
        outage = end.outage
        loss = (outage if isinstance(verdict, MissingGuestVerdict) and transfer_allows_outage
                and not cleanup_failed_locally and end.local_failure is None and not retry_before_settlement
                and outage is not None and monotonic() >= outage.deadline else None)
        error = end.unreachable(retry_before_settlement=retry_before_settlement, loss=loss)
        if isinstance(verdict, MalformedGuestVerdict):
            error.add_note(str(verdict.error))
        if stream is not None and stream.returncode:
            error.add_note(stream_report(stream))
        if first_error is not None:
            error.add_note(str(first_error))
        raise error

    cleanup_detail = end.cleanup_detail()
    if first_error is not None and not isinstance(first_error, Exception):
        first_error.add_note(cleanup_detail)
        raise first_error
    if isinstance(verdict, MalformedGuestVerdict):
        verdict.error.add_note(cleanup_detail)
        raise verdict.error
    if first_error is not None:
        first_error.add_note(cleanup_detail)
        raise first_error
    assert stream is not None
    reply = stream_reply(stream, request['attempt'], len(bootstrap), send, cleanup_detail,
                         tests_started=dispatch.started == end.armed)
    return completed_run(reply, request, source)


class MissingGuestVerdict:
    """The stream delivered no verdict bytes."""


@dataclass(frozen=True)
class MalformedGuestVerdict:
    """The stream delivered an unusable verdict."""

    error: GuestUnavailable


def validated_stream_verdict(stream: subprocess.CompletedProcess[bytes], request: GuestRequest, source: CandidateSource,
                             send: BundleSend, bootstrap_bytes: int, *, tests_started: bool
                             ) -> MacLinuxGateRun | MissingGuestVerdict | MalformedGuestVerdict:
    """Read a complete verdict even when the stream failed after its delivery."""
    result, verdict_end, tail = stream.stdout.partition(b'\n')
    count = tail.removeprefix(b'\n').removesuffix(b'\n').strip(b' \t\r')
    if not result.strip() and (not tail.strip() or count.isdigit()):
        return MissingGuestVerdict()
    if not result.lstrip().startswith(b'{'):
        detail = stream_report(stream)
        if not stream.returncode or result.strip().isdigit():
            last_line = stream.stdout.decode(errors='replace').rstrip().rpartition('\n')[2]
            detail = f'the guest stream gave no byte count ({last_line[-200:]!r}); {detail}'
        return MalformedGuestVerdict(guest_failure(tests_started, detail))
    if not verdict_end:
        return MalformedGuestVerdict(guest_failure(tests_started,
            f'The guest reply is incomplete. {stream_report(stream)}'))
    bundle_bytes: int | BundleSizeUnavailable = BundleSizeUnavailable()
    if tail.endswith(b'\n') and count.isdigit():
        try:
            size = int(count) - bootstrap_bytes
        except ValueError:
            pass
        else:
            if size >= 0:
                bundle_bytes = size
    reply = GuestReply(result.decode(errors='replace'), bundle_bytes, send.form, send.reason,
                       stream_report(stream), tests_started)
    try:
        return completed_run(reply, request, source)
    except GuestUnavailable as error:
        return MalformedGuestVerdict(error)


def stream_reply(stream: subprocess.CompletedProcess[bytes], attempt: str, bootstrap_bytes: int, send: BundleSend,
                 cleanup_detail: str, *, tests_started: bool) -> GuestReply:
    """The reply line and the bundle size from the output of a guest stream that ended, or the guest failure."""
    diagnostics = stream.stderr.decode(errors='replace')
    lines = diagnostics.splitlines()
    if (stream.returncode == GUEST_NOT_LOCKED_STATUS and not tests_started
            and f'{GUEST_ACCEPTED} {attempt}' in lines and run_locked_line(attempt) not in lines):
        raise GuestNotLocked(f'{stream_report(stream)}. {cleanup_detail}')
    if stream.returncode:
        if stream.returncode == MISSING_PREREQUISITE_STATUS and MISSING_PREREQUISITE_MESSAGE in diagnostics:
            raise GuestMissingPrerequisite(diagnostics.strip())
        raise guest_failure(tests_started, f'{stream_report(stream)}. {cleanup_detail}')
    result, _, count = stream.stdout.decode(errors='replace').rstrip().rpartition('\n')
    try:
        bundle_bytes = int(count) - bootstrap_bytes
    except ValueError:
        raise guest_failure(tests_started, f'the guest stream gave no byte count ({count[-200:]!r}); '
                            + f'{stream_report(stream)}. {cleanup_detail}') from None
    return GuestReply(result, bundle_bytes, send.form, send.reason, stream_report(stream), tests_started)


def stream_report(stream: subprocess.CompletedProcess[bytes]) -> str:
    """The exit status and the last 1200 characters of the standard error of the guest stream."""
    return f'SSH or source stream exited {stream.returncode}: {stream_diagnostic(stream.stderr)}'


def stream_diagnostic(stderr: bytes) -> str:
    return ' '.join(stderr.decode(errors='replace').split())[-1200:] or 'no diagnostic'


class GuestResultUnavailable(GuestUnavailable):
    """The guest started tests and supplied no usable result."""


def guest_failure(tests_started: bool, reason: str) -> GuestUnavailable:
    """Distinguish a missing verdict from a failure before tests started."""
    return (GuestResultUnavailable if tests_started else GuestTookNoRun)(reason)


def guest_bundle(repo: Path, settings: GuestSettings) -> FullBundle | DeltaBundle:
    """Probe the guest main commit and omit the history already on the guest."""
    try:
        guest = read_guest_main(settings)
    except (GuestUnavailable, OSError, subprocess.SubprocessError) as error:
        refused = GuestTookNoRun(f'the guest main probe failed: {error}')
        for note in cast(list[str], getattr(error, '__notes__', [])):
            refused.add_note(note)
        raise refused from error
    if isinstance(guest, EmptyGuestMain):
        return FullBundle(BundleReason.FIRST_RUN)
    if subprocess.run(['git', 'cat-file', '-e', f'{guest.commit}^{{commit}}'], cwd=repo,
                      capture_output=True, timeout=TRANSFER_ALLOWANCE_SECONDS, check=False).returncode:
        return FullBundle(BundleReason.SOURCE_LACKS_BASE)
    return DeltaBundle(guest.commit)


def transfer_source(repo: Path, settings: GuestSettings, source: CandidateSource, request: GuestRequest,
                    dispatch: GuestGateDispatch) -> MacLinuxGateRun:
    bundle = guest_bundle(repo, settings)
    with bundle_refs(repo, source, request['attempt']) as prefix:
        return run_remote(repo, settings, source, request, prefix, bundle, dispatch)


@dataclass
class GuestCommand:
    """Run one argv in the guest checkout of a commit of the checkout, and prove that the guest run ended.

    start sends the commit and returns when the guest starts the argv. The output of the argv is the
    output of the stream process. A delta bundle that the guest cannot use is a start failure; the stream
    sends no full bundle after it.
    """

    settings: GuestSettings
    refs: ExitStack = field(default_factory=ExitStack)
    armed: ArmedGuestAttempt | None = None
    process: subprocess.Popen[bytes] | None = None

    def start(self, repo: Path, argv: Sequence[str], *, work: str, unit: str, bootstrap: Path,
              checked: Mapping[Path, bytes]) -> subprocess.Popen[bytes]:
        """Start one run; the bootstrap file holds the request while the stream reads it.

        checked holds the bytes of each file of the checkout that the run must find in the commit. A
        failure before the guest starts the argv raises GuestUnavailable with the guest output, and closes
        the output pipe. While process is None, the guest got no command and started nothing; after it is set,
        only GuestNotLocked and GuestRefusedCommand prove that the guest started nothing (wait_for_start). After
        GuestNotLocked, finish proves no end. The process has one output pipe for its standard output and
        standard error.
        """
        source = checkout_source(repo)
        files = {path.relative_to(repo).as_posix(): data for path, data in checked.items()}
        mismatches = tree_mismatches(repo, source.tree, files)
        if mismatches:
            raise GuestUnavailable(f'the commit for the guest does not hold the checked text of {", ".join(mismatches)}: '
                                   + 'the file changed after the check, or git does not keep it')
        request = GuestCommandRequest(attempt=uuid4().hex, commit=source.commit, tree=source.tree,
                                      origin_main=source.origin_main, runner_commit=source.runner_commit, unit=unit,
                                      work=work, argv=list(argv),
                                      checked=sorted(files))
        data = runner_bootstrap(request)
        _ = bootstrap.write_bytes(data)
        bundle = guest_bundle(repo, self.settings)
        prefix = self.refs.enter_context(bundle_refs(repo, source, request['attempt']))
        send = bundle_send(repo, source, bundle, prefix)
        self.armed = arm_guest(self.settings, request['attempt'])
        link = self.refs.enter_context(guest_link())
        shell = run_shell(self.settings, source, len(data), self.armed)
        arguments = stream_arguments(self.settings, shell, prefix, send, count=False, link=link)
        with bootstrap.open('rb') as stdin:
            self.process = subprocess.Popen(arguments, cwd=repo, stdin=stdin, stdout=subprocess.PIPE,
                                            stderr=subprocess.STDOUT, start_new_session=True, pass_fds=(link,),
                                            env=guest_ssh_environment())
        try:
            wait_for_start(self.process, request['attempt'])
        except BaseException as error:
            assert self.process.stdout is not None
            self.process.stdout.close()
            if isinstance(error, GuestNotLocked):
                self.armed = None
            raise
        return self.process

    def finish(self, failure: BaseException | None = None) -> None:
        """Prove the end of an armed run, then end the guest link and remove the bundle refs.

        failure is the error that ended the run early, if any. A stream that still runs is stopped, and the
        guest kills a run that still holds the lock. An interrupt does not stop the proof; the first one is
        raised after it. A guest that gives no proof raises GuestUnavailable, which names the first error,
        but an interrupt stays the raised error.
        """
        try:
            if self.armed is not None:
                self.prove_end(GuestEndWait(self.settings, self.armed), failure)
        finally:
            self.refs.close()

    def prove_end(self, end: GuestEndWait, failure: BaseException | None) -> None:
        first_error: BaseException | None = None
        while True:
            try:
                # Protect the error handler and the jump to the next attempt.
                while True:
                    # Keep the jump target inside the outer try.
                    if end.proven:
                        break
                    try:
                        if self.process is not None and self.process.poll() is None:
                            stop_ssh_process(self.process)
                        end.run()
                        break
                    except BaseException as error:
                        first_error = first_raised(first_error, error)
                break
            except BaseException as error:
                first_error = first_raised(first_error, error)
        if not end.proven:
            unreachable = end.unreachable()
            earlier = failure if first_error is None else first_raised(failure, first_error)
            if earlier is None:
                raise unreachable
            if not isinstance(earlier, Exception):
                earlier.add_note(str(unreachable))
                raise earlier
            raise GuestUnavailable(f'{unreachable}; the first error: {earlier}') from earlier
        if first_error is not None:
            first_error.add_note(end.cleanup_detail())
            raise first_error


def wait_for_start(process: subprocess.Popen[bytes], attempt: str) -> None:
    """Read the guest output up to the start line of the argv, one byte at a time, so that no argv output is read.

    Output before the start line, other than the lock and refused lines, goes to stderr. A stream that ends
    before the start line raises GuestUnavailable with that output. When it ends before the lock line with
    GUEST_NOT_LOCKED_STATUS, the error is GuestNotLocked. After the refused line, the error is GuestRefusedCommand.
    Both mean that the guest started nothing. A stream that ends with another status can come from a lost SSH
    link after the guest took the lock or printed the start line, so the start is unknown and needs the end proof.
    """
    assert process.stdout is not None
    descriptor = process.stdout.fileno()
    start = run_start_line(attempt).encode('utf-8') + b'\n'
    locked_line = run_locked_line(attempt).encode('utf-8') + b'\n'
    refused_line = run_refused_line(attempt).encode('utf-8') + b'\n'
    locked = refused = False
    before = bytearray()
    line = bytearray()
    while True:
        byte = os.read(descriptor, 1)
        if not byte:
            status = process.wait()
            text = (before + line).decode('utf-8', errors='replace').strip()
            error = (GuestNotLocked if status == GUEST_NOT_LOCKED_STATUS and not locked
                     else GuestRefusedCommand if refused else GuestUnavailable)
            raise error(text or f'the guest stream exited {status} before the argv started')
        line += byte
        if byte == b'\n':
            if bytes(line) == start:
                break
            if bytes(line) == locked_line:
                locked = True
            elif bytes(line) == refused_line:
                refused = True
            else:
                before += line
            line.clear()
    if before:
        _ = sys.stderr.buffer.write(bytes(before))
        _ = sys.stderr.flush()


@dataclass(frozen=True, kw_only=True)
class MacLinuxGateRun(GateRun):
    """Keep the guest's bundle details and skip counts."""

    bundle_bytes: int | BundleSizeUnavailable
    bundle_form: BundleForm
    bundle_reason: BundleReason
    module_skips: dict[str, int]


def completed_run(reply: GuestReply, request: GuestRequest, source: CandidateSource) -> MacLinuxGateRun:
    try:
        return reply_run(reply, request, source)
    except route_errors() as error:
        raise guest_failure(reply.tests_started, f'the guest reply is unusable ({error}); '
                            + f'reply start {reply.result[:200]!r}; {reply.stream_report}') from error


def reply_run(reply: GuestReply, request: GuestRequest, source: CandidateSource) -> MacLinuxGateRun:
    from scripts.aws_target import gate_box, ledger

    row = ledger.mapping(cast(object, json.loads(reply.result)))
    for key in ('attempt', 'commit', 'tree', 'origin_main'):
        if row.get(key) != request[key]:
            raise GuestUnavailable(f'the guest result has a different {key}')
    run = gate_box.decode_run(row['gate'])
    if run.reused_modules:
        offered = {gate_record.reused_module(row) for row in request.get('module_passes', [])}
        if not set(run.reused_modules) <= offered:
            raise GuestUnavailable('the guest result changed the offered module passes')
    test_jobs = tuple(job for job in run.jobs if job.kind is GateJobKind.TEST_MODULE)
    modules = run.test_module_paths()
    if len(modules) != len(source.modules) or frozenset(modules) != source.modules:
        raise GuestUnavailable('the guest result has a different module list')
    type_jobs = tuple((job.kind, job.suite, job.module) for job in run.jobs if job.kind is not GateJobKind.TEST_MODULE)
    type_jobs += tuple((job.kind, *TYPE_CHECK_JOB) for job in run.deadline_waiting if job.kind is GateJobKind.TYPE_CHECK)
    expected = ((GateJobKind.TYPE_CHECK, *TYPE_CHECK_JOB),) if request['type_dirs'] else ()
    if type_jobs != expected:
        raise GuestUnavailable('the guest result has a different type-check job list')
    if row.get('verdict') != ('pass' if run.passed else 'fail'):
        raise GuestUnavailable('the guest result has an invalid verdict')
    skips = {f'scripts/{job.name}': job.times['skipped'] for job in test_jobs
             if isinstance(job.times, dict)}
    return MacLinuxGateRun(run.jobs, run.seconds, run.peak_memory_mib, run.tests_reused, run.selection_certified,
                           run.executions, run.time_limit_report, coverage=source.coverage, red_stop=run.red_stop,
                           deadline_waiting=run.deadline_waiting, reused_modules=run.reused_modules,
                           bundle_bytes=reply.bundle_bytes, bundle_form=reply.bundle_form,
                           bundle_reason=reply.bundle_reason, module_skips=skips)


def record_guest_gate(repo: Path, source: CandidateSource, request: GuestRequest, run: MacLinuxGateRun,
                      samples: GuestGateSamples, record: RecordSelection) -> None:
    """Write the guest verdict and module times to the controller's Buildlog."""
    try:
        from scripts.aws_target import gate_box, ledger

        at = samples.start.at
        row = gate_box.completion_record(run, request['attempt'], source.commit, source.tree, TARGET, at,
                                         samples.end.at, request['mode'])
        # The guest uses a fixed time limit. Keep its rows out of the shared time limit history.
        _ = row.pop('vcpus')
        if not run.time_limit_report and not isinstance(run.red_stop, GateStoppedOnRed):
            row['reason'] = 'Mac Linux guest gate'
        row.update(checkout=str(repo), source=TARGET, dirty=source.commit != source.head, selection=record.name,
                   max_jobs=request['jobs'], mac_load_start=samples.start.mac_load,
                   mac_load_end=samples.end.mac_load)
        executions = gate_box.execution_records(run)
        suite_spans: dict[str, gate_record.WallClockSpan] = {}
        for execution in executions:
            span = execution.wall_clock
            if not isinstance(span, gate_record.WallClockSpan) or span.ended_at < span.started_at:
                continue
            previous = suite_spans.get(execution.suite, span)
            suite_spans[execution.suite] = gate_record.WallClockSpan(
                min(previous.started_at, span.started_at), max(previous.ended_at, span.ended_at))
        suites: list[gate_record.SuiteRun] = []
        for suite in cast(list[gate_record.SuiteRun], row['suites']):
            if suite['suite'] in suite_spans:
                span = suite_spans[suite['suite']]
                suite['wall_s'] = span.ended_at - span.started_at
                suites.append(suite)
        row['suites'] = suites
        gate_record.keep_failure_logs(ledger.text(row, 'id'), TARGET, at,
                                      cast(list[gate_record.ModuleRun], row['modules']), executions)
        path = store.host_file(TARGET, at)
        store.append_line(path, gate_record.row_with_kept_read_sets(row, path.parent))
    except Exception as error:
        gate_record.report_not_written(error)


def route(repo: Path, *, mode: SuiteMode, full: bool, module_time_limit_s: float | None,
          selected: AllModules | TreeSelection, record: RecordSelection | NoGateRecord,
          gate_job: StepJob | GateJobNotRecorded, assignment: PlacementAssignment, type_dirs: Sequence[str] = ()
          ) -> MacLinuxGateRun | GuestNotStarted | GuestGateBlocked | str:
    """Run a gate on the assigned guest.

    The assignment is the one the gate checked at its start. The route consumes its launch permission.
    A None module limit uses the configured full-run limit.
    """
    from scripts.aws_target import cloud_gate
    from scripts.build_queue import admission_records, mac_run, placement
    from scripts.build_queue.execution_identity import attempt_key
    from scripts.build_queue.snapshot_codec import UNKNOWN_CALLER
    from scripts.production import gate

    dispatch: GuestGateDispatch | None = None
    launch: GuestLaunchRecovery | None = None
    completion: placement.AttemptCompleted | placement.NoTerminalReport = placement.NoTerminalReport()

    def release_launch() -> None:
        nonlocal launch
        assert launch is not None
        saved, launch = launch, None
        _release_guest_launch(saved)

    def save_unproven(claim: claim_state.ClaimIdentity, dispatch: GuestGateDispatch,
                      error: GuestEndUnproven) -> GuestEndUnproven:
        nonlocal launch
        end_record = claim_state.GuestEndRecordIdentity(
            attempt_key(dispatch.assignment.episode, dispatch.assignment.attempt), dispatch.claim.claim_id)

        def write_end(outage: GuestLossCandidate | None = None) -> None:
            try:
                _write_guest_end(end_record.attempt_key, end_record.claim_id, error.armed, str(error), outage=outage)
            except OSError as journal_error:
                failure = GuestEndSaveFailed(str(error), error.armed)
                failure.add_note(f'Cannot save the Mac Linux guest end: {journal_error}')
                raise failure from journal_error

        fence_failure = ''
        result: GuestEndUnproven
        try:
            if not isinstance(error, GuestLossCandidate):
                write_end()
                return error
            try:
                saved = save_lost_guest_fence(claim, claim_state.GuestEndRecordWrite(end_record, lambda: write_end(error)))
            except (OSError, ValueError) as fence_error:
                fence_failure = f'Cannot save the lost Mac Linux claim: {fence_error}'
                saved = False
            if saved:
                result = GuestOutage(str(error), error.armed, error.outage_since, claim)
            else:
                fence_failure = fence_failure or 'Cannot save the exact lost Mac Linux claim'
                write_end()
                result = GuestEndSaveFailed(str(error), error.armed)
                result.add_note(fence_failure)
        except GuestEndSaveFailed as failure:
            if fence_failure:
                failure.add_note(fence_failure)
            result = failure
        finally:
            # Keep the launch record if the end record save fails.
            launch = None
        for note in cast(list[str], getattr(error, '__notes__', [])):
            result.add_note(note)
        return result

    @contextmanager
    def reservation() -> Generator[claim_state.ClaimIdentity]:
        with mac_linux_reservation(repo, mode, gate_job) as claim:
            try:
                yield claim
            except GuestEndUnproven as error:
                if dispatch is not None:
                    recorded = save_unproven(claim, dispatch, error)
                    if recorded is not error:
                        raise recorded from error
                raise
            else:
                if dispatch is not None and dispatch.end_unproven is not None:
                    dispatch.end_unproven = save_unproven(claim, dispatch, dispatch.end_unproven)

    def refused(reason: str, *, uncertain_claim: ProviderClaimReference | None = None,
                lock_refused: bool = False) -> GuestNotStarted | GuestGateBlocked:
        nonlocal dispatch
        if dispatch is None:
            if uncertain_claim is None:
                return GuestNotStarted(reason)
            if guest_permission_consumed(assignment, uncertain_claim):
                dispatch = GuestGateDispatch(assignment, uncertain_claim)
        if dispatch is not None:
            if dispatch.arm_requested:
                if dispatch.started is not None:
                    return GuestGateBlocked(reason)
                if dispatch.settled and not lock_refused:
                    reason += '. The guest did not confirm whether the run started.'
                    return GuestNotStarted(reason, settlement_required=True, retry_before_settlement=True)
            else:
                save_guest_no_start(dispatch)
        try:
            release_launch()
        except OSError as error:
            return GuestGateBlocked(f'{reason}. Cannot release the Mac Linux launch holder: {error}')
        if dispatch is None:
            return GuestNotStarted(reason, settlement_required=True)
        return GuestNotStarted(reason, settlement_required=True, retry_before_settlement=True)

    try:
        # natedev selects the modules of a targeted run once; the guest runs that list and selects none itself.
        # run_gate_suites always sends a list for a targeted run without --full, so this guard protects only a future caller.
        if mode is SuiteMode.TARGETED and not full and isinstance(selected, AllModules):
            raise GuestUnavailable('the targeted run has no module list from the natedev selection')
        settings = new_run_settings()
        if not isinstance(settings, GuestSettings):
            return settings
        root = target_config.build_targets_state_root()
        if not root.is_dir():
            return GuestNotStarted(f'The Mac Linux state root {root} must be a directory. '
                                   + 'The admission service creates it at startup. '
                                   + 'To repair it, run build_targets.py setup-mac-linux on natedev.')
        run_time_limit_seconds = settings.run_time_limit_seconds
        if module_time_limit_s is None:
            module_time_limit_s = run_time_limit_seconds
        if not math.isfinite(module_time_limit_s) or module_time_limit_s <= 0:
            raise GuestUnavailable('the module time limit must be positive and finite')
        repo = repo.resolve()
        unit = gate_job.unit if isinstance(gate_job, StepJob) else ''
        if not unit:
            owner = admission_records.request_owner(str(repo))
            unit = owner.unit
            if not unit:
                if (isinstance(owner, admission_records.OwnerNotGiven)
                        or (owner.name == UNKNOWN_CALLER and not owner.session_id)):
                    raise GuestUnavailable('the gate has no owner unit for a numbered copy')
                name = owner.session_id if owner.name == UNKNOWN_CALLER else owner.name
                # Staff names cannot be canonical UUIDs.
                unit = str(uuid5(NAMESPACE_URL, f'{TARGET}:gate-copy-owner:{name}'))
        source = candidate_source(repo, selected)
        if not cloud_gate.accepts_suite_mode(repo, source.commit, mode):
            raise GateRefused(cloud_gate.old_candidate_reason(mode))
        relative_type_dirs = [(repo / name).resolve().relative_to(repo).as_posix() for name in type_dirs]
        guest_attempt = _placed_guest_attempt(attempt_key(assignment.episode, assignment.attempt))
        request = GuestRequest(attempt=guest_attempt, commit=source.commit, tree=source.tree,
                               origin_main=source.origin_main, runner_commit=source.runner_commit,
                               mode=mode.value, full=full,
                               selection=list(selected.paths) if isinstance(selected, TreeSelection) else 'all',
                               type_dirs=relative_type_dirs,
                               type_checker=(gate.type_checker_requirement() or '') if relative_type_dirs else '',
                               module_time_limit_s=module_time_limit_s, run_time_limit_seconds=run_time_limit_seconds,
                               jobs=settings.jobs, unit=unit)
        if isinstance(record, NoGateRecord) and isinstance(selected, TreeSelection) and selected.paths:
            request['named_modules'] = True
        try:
            with reservation() as claim:
                try:
                    identity = read_guest_checkout(settings, repo)
                except (GuestUnavailable, OSError, subprocess.SubprocessError) as error:
                    checkout_failure = GuestTookNoRun(f'the guest checkout probe failed: {error}')
                    record_guest_probe_failure(checkout_failure)
                    raise checkout_failure from error
                settings = replace(settings, checkout_identity=identity)
                launch = _record_guest_launch(assignment, claim, settings)
                if isinstance(launch.retirement_evidence, ManagedGuest):
                    settings = replace(settings, managed_guest=launch.retirement_evidence)
                destination = assignment.destination
                reference = placement.ProviderClaimReference(destination.provider, destination.target, destination.scope,
                                                             launch.claim, assignment.episode, assignment.attempt)
                pending_dispatch = GuestGateDispatch(assignment, reference)
                consume_launch_permission(launch, pending_dispatch)
                dispatch = pending_dispatch
                if sidecar := os.environ.get('BUILDLOG_PLACEMENT_SIDECAR'):
                    with suppress(OSError):
                        admission_records.publish_guest_cpu_count(Path(sidecar), assignment.attempt, request['jobs'])
                run = transfer_source(repo, settings, source, request, dispatch)
        except GuestMissingPrerequisite:
            if dispatch is None:
                raise
            request = request.copy()
            request['attempt'] = guest_attempt + FULL_BUNDLE_RETRY_SUFFIX
            with (reservation(), bundle_refs(repo, source, request['attempt']) as prefix):
                run = run_remote(repo, settings, source, request, prefix,
                                 FullBundle(BundleReason.GUEST_LACKS_PREREQUISITE), dispatch)
        status = 0 if run.passed else next((job.returncode for job in run.jobs if job.returncode), 1)
        checkout_changed = (gate.checked_git(repo, 'rev-parse', 'HEAD') != source.head
                            or cloud_gate.working_tree(repo)[0] != source.tree)
        completion = placement.AttemptCompleted((status or 1) if checkout_changed else status)
        if checkout_changed:
            return GuestGateBlocked('the checkout changed during the guest run')
        if isinstance(record, RecordSelection) and isinstance(dispatch.samples, GuestGateSamples):
            record_guest_gate(repo, source, request, run, dispatch.samples, record)
        return run
    except mac_run.MacRunRefused as error:
        return refused(str(error))
    except (GuestTookNoRun, GuestNotLocked) as error:
        notes = cast(list[str], getattr(error, '__notes__', []))
        return refused(' '.join((str(error), *notes)),
                       uncertain_claim=error.claim if isinstance(error, GuestPermissionUnknown) else None,
                       lock_refused=isinstance(error, GuestNotLocked))
    except GuestEndUnproven as error:
        if error.retry_before_settlement and dispatch is not None and dispatch.started is None:
            notes = cast(list[str], getattr(error, '__notes__', []))
            return GuestNotStarted(' '.join((str(error), *notes)), settlement_required=True,
                                   retry_before_settlement=True)
        raise
    except GuestResultUnavailable as error:
        notes = cast(list[str], getattr(error, '__notes__', []))
        raise GateResultUnknown(f'{TARGET}: ' + ' '.join((str(error), *notes))) from error
    except route_errors() as error:
        notes = cast(list[str], getattr(error, '__notes__', []))
        detail = ' '.join((str(error), *notes))
        if dispatch is not None:
            return GuestGateBlocked(detail) if dispatch.arm_requested else refused(detail)
        return f'{TARGET}: {detail}'
    finally:
        if dispatch is not None and (dispatch.settled or dispatch.end_unproven is not None):
            settle_guest_dispatch(dispatch, completion)
        if launch is not None and (dispatch is None or not dispatch.settled):
            try:
                release_launch()
            except OSError as error:
                print(f'Cannot save the Mac Linux guest end: {error}', file=sys.stderr, flush=True)


def sandboxed_suite_command(tmp: Path, command: Sequence[str], *, gate_parent: Path) -> list[str]:
    # Mount the guest root before mounting proc for the new PID namespace.
    return ['bwrap', '--die-with-parent', '--unshare-pid', '--dev-bind', '/', '/',
            '--proc', '/proc', '--bind', str(tmp), str(TEMP), '--tmpfs', '/dev/shm',
            '--setenv', 'TMPDIR', str(TEMP), '--bind', str(gate_parent), str(gate_parent), '--', *command]


def guest_tool(real: Path, copy: Path) -> bool:
    """A real file path outside the copy that is in a tool folder or is a compiled file; natedev trusts the same."""
    if real.is_relative_to(copy):
        return False
    if any(real.is_relative_to(folder) for folder in TOOL_FOLDERS):
        return True
    try:
        with real.open('rb') as handle:
            return handle.read(len(COMPILED_START)) == COMPILED_START
    except OSError:
        return False


EntryKind = Literal['folder', 'file', 'link', 'other', 'missing']


def entry_kind(path: str, *, follow: bool = True) -> EntryKind:
    """The kind of the entry at the path: os.stat follows a link, and os.lstat does not. A file is a regular
    file; other is a FIFO, a socket or a device.

    ENOENT and ENOTDIR mean missing. Each other OSError, such as ENAMETOOLONG or ELOOP, is raised, so that
    the caller refuses the word and does not take the entry as missing.
    """
    try:
        mode = (os.stat if follow else os.lstat)(path).st_mode
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENOTDIR):
            return 'missing'
        raise
    if stat.S_ISDIR(mode):
        return 'folder'
    if stat.S_ISREG(mode):
        return 'file'
    return 'link' if stat.S_ISLNK(mode) else 'other'


def main_folder(path: str) -> bool:
    """Tell if python runs a file of the folder when it gets the folder as its script.

    Python imports __main__ from the folder, so each entry with that name and any suffix counts, for example
    __main__.py or __main__.pyc. A folder that cannot be listed counts too, because python can still open a
    file in it by its name. A stat error other than a missing entry, such as ELOOP or ENAMETOOLONG, counts
    too, because the check cannot tell what the path names.
    """
    try:
        if entry_kind(path) != 'folder':
            return False
        return any(name.startswith('__main__') for name in os.listdir(path))
    except OSError:
        return True


def unchecked_entry(path: Path, error: OSError) -> str:
    """The reason for a path that the guest cannot stat: the check cannot tell what the path names."""
    return f'{path} cannot be checked ({error.strerror or type(error).__name__})'


def unread_entry(copy: Path, word: str) -> str:
    """The reason that the word can name a guest entry that natedev did not read, or empty. The path starts at
    the copy.

    A word with a slash must have no .. and no symbolic link in a part, and its last part must not exist. A word
    with no slash names one entry of the copy, and a plain folder passes: cargo test runs with a test folder.
    The check uses lstat on each part, so it follows no link outside the read limit. A missing part ends the path;
    each other lstat error is a refusal, because the guest cannot tell what the path names.
    """
    parts = Path(word).parts
    slash = '/' in word
    if slash and '..' in parts:
        return 'the path has ..'
    mode = stat.S_IFDIR
    for end in range(1, len(parts) + 1):
        path = copy.joinpath(*parts[:end])
        try:
            mode = path.lstat().st_mode
        except OSError as error:
            if error.errno in (errno.ENOENT, errno.ENOTDIR):
                return ''
            return unchecked_entry(path, error)
        if stat.S_ISLNK(mode):
            return f'{path} is a symbolic link'
    if not slash and stat.S_ISDIR(mode):
        return ''
    return f'the guest has a file at {copy.joinpath(*parts)}'


def command_refusal(copy: Path, argv: Sequence[str], checked: Sequence[str], search_path: str) -> str:
    """The reason that the guest does not start the argv, or empty. The guest runs only a file that natedev
    read, or a tool.

    checked holds the path in the checkout of each word that natedev read a file for; the copy holds its checked
    blob. A later word must name no main_folder, because python runs a __main__ file of that folder, such as
    __main__.py or __main__.pyc. A later word and a word with a slash that natedev did not read must name no
    unread_entry. For a word with no slash, each match on the guest PATH must be a guest_tool, because a wrapper
    can start a later match. A later word also counts each readable match, because bash finds a script name on
    PATH with no execute bit.

    The check reads PATH outside the read limit. The limit temporary and shared memory mounts start empty, so the limit PATH
    finds no file there that the check does not see.
    """
    copy = copy.resolve()
    for index, word in enumerate(argv):
        if index:
            try:
                # entry_kind names a stat error first; main_folder alone takes it as a __main__ folder.
                folder = entry_kind(str(copy / word)) == 'folder'
            except OSError as error:
                return (f'The guest refuses the command word {word}: {unchecked_entry(copy / word, error)}, '
                        + 'and natedev read no file there.')
            if folder and main_folder(str(copy / word)):
                return (f'The guest refuses the command word {word}: python runs a __main__ file of the folder '
                        + f'{copy / word}, and natedev read no file there.')
        if (index or '/' in word) and Path(word).as_posix() not in checked:
            reason = unread_entry(copy, word)
            if reason:
                return f'The guest refuses the command word {word}: {reason}, and natedev read no file there.'
        if '/' in word:
            continue
        for folder in os.get_exec_path({'PATH': search_path}):
            match = copy / folder / word
            if (match.is_file() and (os.access(match, os.X_OK) or (index and os.access(match, os.R_OK)))
                    and not guest_tool(match.resolve(), copy)):
                return (f'The guest refuses the command word {word}: the guest PATH finds {match}, a program file '
                        + 'that natedev did not read; use a file in the checkout.')
    return ''


def home_folder(environment: Mapping[str, str]) -> Path:
    return Path(environment.get('HOME') or Path.home())


def output_folder(checkout: Path, environment: Mapping[str, str]) -> Path:
    """The one cargo build output folder of the run: CARGO_TARGET_DIR when it is set, else the checkout target."""
    return checkout / environment.get('CARGO_TARGET_DIR', 'target')


def bindable(path: Path, home: Path, *, read: bool) -> bool:
    """The limit can bind the path: it exists, it holds no home folder, and no part of it is a link.

    The program can write a read and write folder, so it can put a link there for the next run. A read only
    bind can have a link into /nix/store, because no one can change that file.
    """
    real = Path(os.path.realpath(path))
    return (os.path.lexists(path) and not home.is_relative_to(path)
            and (real == Path(os.path.normpath(path)) or (read and real.is_relative_to(STORE))))


def shown(folder: Path, kept: Sequence[Path]) -> bool:
    """A PATH folder that the limit adds: absolute, not in a system folder, and it holds no temp folder or
    checkout."""
    return (folder.is_absolute() and not any(folder.is_relative_to(system) for system in SYSTEM_FOLDERS)
            and not any(path.is_relative_to(folder) for path in kept))


def unowned(folder: Path) -> Iterator[Path]:
    """Each entry under the folder that root does not own; a link is no entry, because its target is bound or
    hidden on its own. A folder that cannot be read is skipped: the program cannot read it either."""
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return
    for entry in entries:
        if entry.is_symlink():
            continue
        try:
            owner = entry.stat(follow_symlinks=False).st_uid
        except OSError:
            continue
        if owner != 0:
            yield Path(entry.path)
        elif entry.is_dir(follow_symlinks=False):
            yield from unowned(Path(entry.path))


def hidden_words() -> list[str]:
    """The bwrap words that hide each entry of a system folder that root does not own: an empty read only folder
    over a folder, /dev/null over a file."""
    words: list[str] = []
    for folder in OWNED_FOLDERS:
        for path in unowned(folder):
            words += (['--tmpfs', str(path), '--remount-ro', str(path)] if path.is_dir()
                      else ['--ro-bind', os.devnull, str(path)])
    return words


def read_paths(environment: Mapping[str, str], kept: Sequence[Path]) -> list[Path]:
    """The paths of the program environment that the run reads: the rustup folder, the cargo bin folder and
    config, and each PATH folder that the limit adds. kept holds the temp folder and the checkout."""
    home = home_folder(environment)
    cargo_home = Path(environment.get('CARGO_HOME') or home / '.cargo')
    folders = [Path(entry) for entry in environment.get('PATH', '').split(':') if entry]
    return [Path(environment.get('RUSTUP_HOME') or home / '.rustup'), cargo_home / 'bin', cargo_home / 'config.toml',
            *(folder for folder in folders if shown(folder, kept))]


def written_paths(checkout: Path, environment: Mapping[str, str]) -> list[Path]:
    """Return the checkout, the Cargo registry and git folders, and the Cargo lock files."""
    home = home_folder(environment)
    cargo_home = Path(environment.get('CARGO_HOME') or home / '.cargo')
    return [checkout, cargo_home / 'registry', cargo_home / 'git', *(cargo_home / name for name in CARGO_LOCKS)]


def limit_words(bwrap: str, status_fd: int, temp: Path, checkout: Path, home: Path, read: Iterable[Path],
                write: Iterable[Path]) -> list[str]:
    """The bwrap words that start a program in its checkout under the read limit; the argv comes after them.

    The attempt temp folder is /tmp, and its bind comes first, so a later bind under /tmp stays visible. A read
    and write bind comes after each read only bind, so a read and write folder in a read only folder stays
    writable. Only a path that is bindable with the home folder is bound. bwrap writes its status lines to
    status_fd.
    """
    words = [bwrap, '--json-status-fd', str(status_fd), '--die-with-parent', '--unshare-pid', '--unshare-net',
             '--dev', '/dev', '--proc', '/proc', '--bind', str(temp), str(TEMP)]
    for system in SYSTEM_FOLDERS:
        words += ['--ro-bind-try', str(system), str(system)]
    words += hidden_words()
    for option, paths in (('--ro-bind', read), ('--bind', write)):
        for item in dict.fromkeys(paths):
            if bindable(item, home, read=option == '--ro-bind'):
                words += [option, str(item), str(item)]
    # The root of the limit is not writable, so a write to a folder that is not bound fails at once.
    # Empty wrapper values turn off the Cargo config wrapper.
    return [*words, '--remount-ro', '/', '--setenv', 'TMPDIR', str(TEMP), '--setenv', 'CARGO_NET_OFFLINE', 'true',
            '--setenv', 'RUSTC_WRAPPER', '', '--setenv', 'CARGO_BUILD_RUSTC_WRAPPER', '',
            '--unsetenv', 'SCCACHE_DIR', '--unsetenv', 'SCCACHE_CACHE_SIZE', '--unsetenv', 'SCCACHE_SERVER_UDS',
            '--chdir', str(checkout), '--']


def setup_failed(status: int, status_fd: int) -> bool:
    """bwrap did not set up the limit or did not start the program.

    bwrap then exits with 1 and writes no exit-code line; it writes that line only when the program ends.
    """
    if status != 1:
        return False
    os.set_blocking(status_fd, False)
    data = b''
    try:
        while chunk := os.read(status_fd, 65536):
            data += chunk
    except BlockingIOError:
        pass
    return EXIT_STATUS.search(data) is None


def limited_command(bwrap: str, status_fd: int, tmp: Path, copy: Path, environment: Mapping[str, str], home: Path,
                    attempt: str, argv: Sequence[str]) -> list[str]:
    """Start the command in the leased folder under the read limit.

    The program writes the copy and its Cargo folders. The copy holds the run home and the build output.
    The program sees the attempt temp folder as /tmp.
    The limit binds no path that holds the guest account home. START_SHELL prints the start line in the limit.
    """
    write = [*written_paths(copy, environment), output_folder(copy, environment)]
    words = limit_words(bwrap, status_fd, tmp, copy, home, read_paths(environment, [tmp, copy]), write)
    return [*words, '/bin/sh', '-c', START_SHELL, run_start_line(attempt), *argv]


def refuse_run(reason: str, attempt: str) -> int:
    """Print the reason and the refused line: the guest started nothing."""
    print(reason, file=sys.stderr, flush=True)
    print(run_refused_line(attempt), flush=True)
    return 1


def run_limited(tmp: Path, argv: Sequence[str], copy: Path, environment: dict[str, str], attempt: str) -> int:
    """Run the argv of a hand made run under the read limit, with its output on the stream standard output.

    When bwrap is missing or does not set up the limit, the program does not start, and the guest refuses the run.
    """
    bwrap = shutil.which('bwrap')
    if bwrap is None:
        return refuse_run(BWRAP_MISSING, attempt)
    status_read, status_write = os.pipe()
    try:
        try:
            command = limited_command(bwrap, status_write, tmp, copy, environment, Path.home(), attempt, argv)
            status = subprocess.run(command, cwd=copy, env=environment, stdin=subprocess.DEVNULL, check=False,
                                    pass_fds=(*build_folders.held_build_folder_descriptors(), status_write)).returncode
        finally:
            os.close(status_write)
        if setup_failed(status, status_read):
            return refuse_run(BWRAP_FAILED.format(status=status), attempt)
        return status
    finally:
        os.close(status_read)


def _copy_guest_fact_cache(source: Path, target: Path) -> None:
    """Replace the target with a complete copy of the cache."""
    with TemporaryDirectory(dir=target.parent) as folder:
        temporary = Path(folder) / target.name
        _ = shutil.copyfile(source, temporary)
        os.replace(temporary, target)


def _publish_guest_fact_cache(source: Path, kept: Path, original: os.stat_result | None) -> None:
    """Publish a changed run cache while holding the kept cache lock."""
    try:
        try:
            current = source.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISREG(current.st_mode):
            return
        if original is not None and (current.st_ino, current.st_size, current.st_mtime_ns) == (
                original.st_ino, original.st_size, original.st_mtime_ns):
            return
        # The limited command can replace a parent folder with a link.
        if source.resolve(strict=True) != source:
            return
        kept.parent.mkdir(parents=True, exist_ok=True)
        with kept.with_suffix('.lock').open('ab') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            _copy_guest_fact_cache(source, kept)
    except OSError as error:
        print(f'Guest fact cache copy out failed: {error}', file=sys.stderr)


@contextmanager
def _guest_fact_cache(repository: str, environment: Mapping[str, str]) -> Generator[None]:
    """Copy the kept facts into the run and publish its new snapshot when the run ends."""
    if 'GATE_STATE_DIR' in environment:
        print('Guest fact cache is off because GATE_STATE_DIR is set.', file=sys.stderr)
        yield
        return

    from scripts.lib.gate_state_paths import DEFAULT_GATE_STATE_DIR
    from scripts.production import affected_modules

    state = Path(DEFAULT_GATE_STATE_DIR)
    home = Path(environment['HOME'])
    source = home.joinpath(*state.parts[1:], affected_modules.FACT_CACHE_NAME)
    with ExitStack() as lease:
        try:
            if source.resolve() != source:
                raise ValueError('The run cache path contains a link.')
            main = lease.enter_context(build_folders.leased_build_folder(build_folders.MainOutput(repository)))
            build_folders.mark_folder_use(main)
            kept = main / state.name / source.name
            source.parent.mkdir(parents=True, exist_ok=True)
            if kept.exists():
                _copy_guest_fact_cache(kept, source)
            original = None
            with suppress(FileNotFoundError):
                original = source.stat()
            _ = lease.callback(_publish_guest_fact_cache, source, kept, original)
        except (OSError, ValueError) as error:
            print(f'Guest fact cache copy in failed: {error}', file=sys.stderr)
        yield


def prepare_guest_gate_parent(checkout: Path, account_home: Path) -> Path:
    """Prepare the host directory before Bubblewrap binds it."""
    root = build_folders.configured_target_gate_root(TARGET)
    parent = build_folders.checkout_gate_test_runs_parent(checkout, root, machine=TARGET)
    if parent.is_relative_to(account_home.resolve()) or build_folders.gate_parent_in_checkout(parent):
        raise GuestUnavailable(f'{parent}: the guest gate parent must be outside the account home and Git checkouts')
    if not root.is_dir():
        raise GuestUnavailable(f'{root}: the configured guest gate root must be an existing directory')
    build_folders.make_test_runs_parent(parent)
    return parent


def prepare_guest_folder(source: Path, checkout: Path, commit: str) -> Path:
    """Set up the commit in the leased folder and retain its Cargo output."""
    reserved = ('target', build_folders.COPY_USE_STAMP)
    target = build_folders.fixed_cargo_folder(checkout)
    build_copies.prepare_fixed_checkout(source, checkout, commit, reserved=reserved)
    for name in reserved:
        git_exclude.ensure_excluded(checkout, f'/{name}')
    target.mkdir(exist_ok=True)
    build_folders.mark_folder_use(checkout)
    return target


def save_guest_build_folder(source: Path, checkout: Path, attempt: str) -> None:
    """Record the exact folder before the guest starts work."""
    if re.fullmatch(r'[0-9a-z-]+', attempt) is None:
        raise GuestUnavailable('The guest attempt ID is invalid.')
    record = source / '.git' / f'{GUEST_FOLDER_RECORD_PREFIX}.{attempt}'
    if os.path.lexists(record):
        raise GuestUnavailable(f'{record}: the guest attempt already has a saved build folder.')
    atomic_file.write_text_atomic(record, str(checkout.resolve()) + '\n', new_file_mode=0o600)
    marker = build_folders.copy_keep_file(checkout)
    atomic_file.write_text_atomic(marker, str(record) + '\n', new_file_mode=0o600)


def check_guest_placement(request_path: Path) -> int:
    """Check the published checkout with the live allocator paths."""
    try:
        source = Path.cwd()
        repository = build_folders.repo_word(source)
        checkout_source = build_folders.FixedCheckoutSource(source, build_folders.FixedCheckoutRegistration.MAC_LINUX)
        _ = build_folders.check_fixed_repository_placement(repository, machine=TARGET, checkout_source=checkout_source)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return refuse_run(str(error), guest_request(request_path)['attempt'])
    return 0


def run_guest(request_path: Path) -> int:
    """Run the gate or command in the guest's fixed repository folder."""
    request = guest_request(request_path)
    main = Path.cwd()
    repository = build_folders.repo_word(main)
    checkout_source = build_folders.FixedCheckoutSource(main, build_folders.FixedCheckoutRegistration.MAC_LINUX)
    with ExitStack() as allocation:
        _ = allocation.enter_context(build_folders.inherit_build_lock(RUN_LOCK_FD))
        try:
            checkout = allocation.enter_context(
                build_folders.fixed_repository_build_folder(
                    repository, machine=TARGET, unit=request['unit'], checkout_source=checkout_source))
        except build_folders.InvalidFixedBuildRoot as error:
            return refuse_run(str(error), request['attempt'])
        save_guest_build_folder(main, checkout, request['attempt'])
        target = prepare_guest_folder(main, checkout, request['commit'])
        with build_folders.tool_folder(TARGET, target) as runtime:
            home = runtime / 'home'
            (home / '.claude').mkdir(parents=True)
            (home / '.claude/config').symlink_to(checkout / 'config', target_is_directory=True)
            browser = shutil.which('chromium')
            if browser is None:
                raise GuestUnavailable('Chromium is absent from the guest PATH.')
            binaries = runtime / 'bin'
            binaries.mkdir()
            (binaries / 'google-chrome').symlink_to(browser)
            runtime_dir = runtime / 'xdg'
            runtime_dir.mkdir(mode=0o700)
            tmp = runtime / 'tmp'
            tmp.mkdir()
            environment = {**os.environ, 'CARGO_TARGET_DIR': str(target),
                           'CARGO_BUILD_BUILD_DIR': str(target),
                           GUEST_FOLDER_LOCK_ENV: str(build_folders.build_folder_lock_fd(checkout)),
                           'HOME': str(home), 'XDG_RUNTIME_DIR': str(runtime_dir),
                           'XDG_CACHE_HOME': str(home / '.cache'), 'TMPDIR': str(tmp),
                           'CARGO_HOME': str(home / '.cargo'), 'RUSTUP_HOME': str(home / '.rustup'),
                           'PATH': str(binaries) + os.pathsep + os.environ['PATH']}
            if 'argv' in request:
                command = list(request['argv'])
                refusal = command_refusal(checkout, command, request['checked'], environment['PATH'])
                if refusal:
                    return refuse_run(refusal, request['attempt'])
                with _guest_fact_cache(repository, environment):
                    return run_limited(tmp, command, checkout, environment, request['attempt'])
            if request['type_dirs']:
                environment['GATE_STATE_DIR'] = str(runtime / 'gate-state')
            account_home = Path.home()
            gate_parent = prepare_guest_gate_parent(checkout, account_home)
            environment['MAC_LINUX_GUEST_HOME'] = str(account_home)
            environment['MAC_LINUX_GUEST_BUILD_ROOT'] = str(checkout.parent.parent)
            environment['MAC_LINUX_GUEST_GATE_PARENT'] = str(gate_parent)
            return run_sandboxed_gate(tmp, request['jobs'], request_path, checkout, environment, gate_parent=gate_parent)

def run_sandboxed_gate(tmp: Path, jobs: int, request_path: Path, copy: Path, environment: dict[str, str],
                       *, gate_parent: Path) -> int:
    """Forward the gate's reply pipe to SSH. Send the gate's standard output to standard error."""
    with build_folders.authorized_removal_parent(gate_parent / ".gate-root", root=gate_parent) as parent:
        identity = os.fstat(parent.directory)
        # The sandbox mounts a private tmpfs, so the suite can see another root identity than the host.
        root = build_folders.configured_target_gate_root(TARGET).resolve()
        info = root.stat()
        host_root = build_folders.HostGateRoot(root, (info.st_dev, info.st_ino))
        guest_environment = {**environment, "MAC_LINUX_GUEST_GATE_IDENTITY": f"{identity.st_dev}:{identity.st_ino}",
                             "MAC_LINUX_GUEST_GATE_ROOT": host_root.text()}
        # The sandbox cannot use the caller's config read logs.
        for name in (conf_reads.CONF_INPUT_SCOPE, conf_reads.CONF_READ_LOG, conf_reads.CONF_SHIFT_READ_LOG):
            _ = guest_environment.pop(name, None)
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, 'rb') as incoming, os.fdopen(write_fd, 'wb') as outgoing:
            command = gate_entry_command(jobs, Path(__file__).resolve(), request_path, write_fd)
            with subprocess.Popen(session_command(tmp, command, gate_parent=gate_parent), cwd=copy, env=guest_environment,
                                  stdin=subprocess.DEVNULL,
                                  stdout=sys.stderr.fileno(),
                                  pass_fds=(*build_folders.held_build_folder_descriptors(), write_fd)) as child:
                outgoing.close()
                try:
                    while chunk := incoming.read1():
                        _ = sys.stdout.buffer.write(chunk)
                        _ = sys.stdout.buffer.flush()
                finally:
                    incoming.close()
                return child.wait()


def session_command(tmp: Path, command: Sequence[str], *, gate_parent: Path) -> list[str]:
    """The sandbox command, under dbus-run-session if the guest has it."""
    if shutil.which('dbus-run-session'):
        command = ['dbus-run-session', '--', *command]
    return sandboxed_suite_command(tmp, command, gate_parent=gate_parent)


def gate_entry_command(jobs: int, runner: Path, request_path: Path, reply: int) -> list[str]:
    """Start the archived runner in the leased folder."""
    return [str(runner.parents[1] / 'lib/py'), '-X', f'cpu_count={jobs}',
            str(runner), str(request_path), RUN_COPY, str(reply)]


def guest_request(path: Path) -> GuestRequest | GuestCommandRequest:
    return cast(GuestRequest | GuestCommandRequest, json.loads(path.read_text(encoding='utf-8')))


@final
class GuestSuiteReportStream(TextIOBase):
    """Send the lines from gate stdout through the reply descriptor."""

    def __init__(self, reply: TextIO) -> None:
        super().__init__()
        self.reply = reply
        self.lock = Lock()
        self.pending = ''

    def send_progress(self, record: str | dict[str, GuestUseRecord]) -> None:
        with self.lock:
            print(GUEST_PROGRESS + json.dumps(record), file=self.reply, flush=True)

    @override
    def write(self, text: str, /) -> int:
        with self.lock:
            *lines, tail = text.split('\n')
            for line in lines:
                print(GUEST_REPORT + json.dumps(self.pending + line + '\n'), file=self.reply, flush=True)
                self.pending = ''
            self.pending += tail
        return len(text)

    @override
    def flush(self) -> None:
        with self.lock:
            if self.pending:
                print(GUEST_REPORT + json.dumps(self.pending), file=self.reply, flush=True)
                self.pending = ''


def guest_resident_bytes(pid: int, proc: Path = PROC_ROOT) -> int | None:
    """Read the RSS of the gate and its descendants in the guest PID namespace."""
    from scripts.lint.memory_admit import process_table, process_tree

    try:
        processes = process_table(proc)
    except OSError:
        return None
    if pid not in processes:
        return None
    pages = 0
    for member in process_tree({pid: processes[pid].start}, processes):
        try:
            resident = int((proc / str(member) / 'statm').read_bytes().split()[1])
        except (OSError, ValueError, IndexError):
            if member == pid:
                return None
        else:
            pages += resident
    return pages * os.sysconf('SC_PAGE_SIZE')


@contextmanager
def report_guest_memory(attempt: str, reply: int, reply_lock: Lock) -> Generator[None]:
    """Send samples only when the reply pipe can accept them at once."""
    try:
        # Reopen the pipe so the regular reply writer keeps its blocking mode.
        descriptor = os.open(f'/proc/self/fd/{reply}', os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        yield
        return
    stopped = Event()

    def sample() -> None:
        previous: machine_sample.CpuTicks | machine_sample.Unmeasured = machine_sample.Unmeasured.VALUE
        busy_total = 0.0
        busy_samples = 0
        try:
            while not stopped.is_set():
                ticks = machine_sample.read_cpu_ticks(PROC_ROOT / 'stat')
                busy = None
                if (isinstance(previous, machine_sample.CpuTicks) and isinstance(ticks, machine_sample.CpuTicks)
                        and all(current >= before for current, before in zip(ticks, previous, strict=True))):
                    elapsed = ticks.total - previous.total
                    idle = ticks.idle - previous.idle
                    waiting = ticks.iowait - previous.iowait
                    if elapsed > 0:
                        busy = 100 * (elapsed - idle - waiting) / elapsed
                        busy_total += busy
                        busy_samples += 1
                previous = ticks
                used = guest_resident_bytes(os.getpid())
                if used is not None:
                    record = admission_records.GuestMemoryReport(attempt=attempt, resident_bytes=used)
                    if busy is not None:
                        record['cpu'] = {'now': busy, 'average': busy_total / busy_samples}
                    line = (GUEST_MEMORY + json.dumps(record) + '\n').encode()
                    if len(line) <= PIPE_BUF and reply_lock.acquire(blocking=False):
                        try:
                            if not stopped.is_set():
                                with suppress(BlockingIOError):
                                    _ = os.write(descriptor, line)
                        finally:
                            reply_lock.release()
                _ = stopped.wait(admission_records.GUEST_MEMORY_INTERVAL_SECONDS)
        except OSError:
            pass
        finally:
            os.close(descriptor)

    try:
        Thread(target=sample, name='guest memory', daemon=True).start()
    except (OSError, RuntimeError):
        os.close(descriptor)
    try:
        yield
    finally:
        stopped.set()


def install_guest_type_checker(requirement: str) -> None:
    """Find uv, then install natedev's basedpyright for this run, as the AWS box does.

    The guest image has no basedpyright. A set GATE_BASEDPYRIGHT names the tool, as in gate.py, so nothing is installed.
    """
    from scripts.production import gate

    for tool in (os.environ.get('GATE_UV', 'uv'), os.environ.get('GATE_BASEDPYRIGHT')):
        if tool is not None and shutil.which(tool) is None:
            raise GuestUnavailable(f'The guest cannot find the type-check tool {tool}.')
    if 'GATE_BASEDPYRIGHT' in os.environ:
        return
    if not requirement:
        raise GuestUnavailable('The gate request names no basedpyright version, because natedev cannot read its own.')
    installed = gate.install_type_checker(requirement)
    if isinstance(installed, str):
        raise GuestUnavailable(f'The guest cannot install {requirement}: {installed}')
    os.environ['GATE_BASEDPYRIGHT'] = str(installed)


def run_copy(request_path: Path, reply: int) -> None:
    """Send the candidate's progress, report lines, and final result."""
    os.set_inheritable(reply, False)
    from scripts.copies import copies
    from scripts.production import gate
    from scripts.production.gate_routes import ALL_MODULES, SelectedModules
    from scripts.test_times.gate_record import GateTimeLimit

    repo = Path.cwd()
    request = guest_request(request_path)
    if 'argv' in request:
        raise GuestUnavailable('The gate run got a command request.')
    if os.cpu_count() != request['jobs']:
        raise GuestUnavailable(f'The guest Python did not set the CPU count to {request["jobs"]}.')
    type_dirs = tuple((repo / name).resolve() for name in request['type_dirs'])
    if any(not path.is_relative_to(repo) for path in type_dirs):
        raise GuestUnavailable('A type-check path leaves the leased folder.')
    if type_dirs:
        install_guest_type_checker(request.get('type_checker', ''))
    folder_descriptor = int(os.environ.pop(GUEST_FOLDER_LOCK_ENV))
    descriptors = (folder_descriptor, RUN_LOCK_FD)
    refs = subprocess.check_output(['git', 'rev-parse', 'HEAD', ORIGIN_MAIN, 'HEAD^{tree}'], cwd=repo,
                                   text=True, pass_fds=descriptors).splitlines()
    commit, origin_main, tree = refs
    if commit != request['commit'] or origin_main != request['origin_main']:
        raise GuestUnavailable('The guest checkout refs differ from the request.')
    if tree != request['tree']:
        raise GuestUnavailable('The guest checkout differs from the request.')
    selection = request['selection']
    token = copies.COMMAND_LOCKS.set(descriptors)
    home = Path(os.environ.pop('MAC_LINUX_GUEST_HOME'))
    gate_parent = Path(os.environ.pop('MAC_LINUX_GUEST_GATE_PARENT'))
    device, inode = os.environ.pop('MAC_LINUX_GUEST_GATE_IDENTITY').split(':')
    host_root = build_folders.HostGateRoot.parse(os.environ.pop('MAC_LINUX_GUEST_GATE_ROOT'))
    print(guest_start_line(request['attempt'], repo, home), file=sys.stderr, flush=True)
    try:
        with (build_folders.use_build_root(Path(os.environ.pop('MAC_LINUX_GUEST_BUILD_ROOT'))),
              build_folders.inherit_build_lock(RUN_LOCK_FD),
              build_folders.inherit_build_lock(folder_descriptor),
              build_folders.verified_guest_removal_root(gate_parent, (int(device), int(inode)), host_root=host_root),
              os.fdopen(reply, 'w', encoding='utf-8') as output):
            with GuestSuiteReportStream(output) as report, redirect_stdout(report):
                def send_use() -> None:
                    # A progress record that is an object carries the use; a controller that reads only strings skips it.
                    use: GuestUseRecord = {'vcpus': request['jobs'], 'used': guest_used_bytes(), 'pid': os.getpid()}
                    report.send_progress({'use': use})

                def send_progress(line: str) -> None:
                    report.send_progress(line)
                    send_use()

                send_use()

                # Older gate code can omit these fields.
                if hasattr(gate.WholeMachine, 'report_pending_jobs'):
                    machine = gate.WholeMachine(module_progress=send_progress, rerun_failed_modules=True,
                                                report_pending_jobs=True)
                elif hasattr(gate.WholeMachine, 'rerun_failed_modules'):
                    machine = gate.WholeMachine(module_progress=send_progress, rerun_failed_modules=True)
                elif hasattr(gate.WholeMachine, 'module_progress'):
                    machine = gate.WholeMachine(module_progress=send_progress)
                else:
                    machine = gate.WholeMachine()
                suites = gate.run_suites
                if hasattr(gate, 'MacLinuxGuestGateParent'):
                    suites = partial(suites, suite_location=gate.MacLinuxGuestGateParent(gate_parent, home))
                if selection == 'all':
                    selected = ALL_MODULES
                elif request.get('named_modules') is True and hasattr(gate, 'NamedModules'):
                    selected = gate.NamedModules(tuple(selection))
                else:
                    selected = SelectedModules(tuple(selection))
                with report_guest_memory(request['attempt'], reply, report.lock):
                    run = suites(repo, type_dirs=tuple(map(str, type_dirs)), full=request['full'],
                                 mode=SuiteMode(request['mode']), machine=machine,
                                 selected=selected,
                                 module_time_limit_s=request['module_time_limit_s'],
                                 time_limit=GateTimeLimit(request['run_time_limit_seconds']))
            from scripts.aws_target import gate_box

            with report.lock:
                print(json.dumps({'attempt': request['attempt'], 'commit': commit, 'tree': tree, 'origin_main': origin_main,
                                  'verdict': 'pass' if run.passed else 'fail', 'gate': gate_box.encode_run(run)}),
                      file=output, flush=True)
    finally:
        copies.COMMAND_LOCKS.reset(token)


if __name__ == '__main__':
    if sys.argv[1:2] == ['end-guest']:
        raise SystemExit(end_guest(sys.argv[2] if len(sys.argv) == 3 else ''))
    if sys.argv[1:2] == ['--reconcile-end']:
        reconcile_guest_end(sys.argv[2], int(sys.argv[3]))
    elif sys.argv[2:3] == [RUN_COPY]:
        run_copy(Path(sys.argv[1]), int(sys.argv[3]))
    elif sys.argv[2:3] == ['--check-placement']:
        raise SystemExit(check_guest_placement(Path(sys.argv[1])))
    else:
        raise SystemExit(run_guest(Path(sys.argv[1])))

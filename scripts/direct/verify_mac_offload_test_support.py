"""Exercise verify.sh Mac offload routing with disposable command stand-ins."""

from __future__ import annotations

from scripts.lib.berth_test_support import write_unconfigured_berth
from scripts.lib.py_floor_test_support import seed_interpreter_cache

from scripts.lib.build_folders_test_support import tool_folders

import json
import os
import errno
import select
import signal
import shutil
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import contextlib
from contextlib import contextmanager
from collections.abc import Callable, Generator, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from secrets import token_hex
from typing import TYPE_CHECKING, ClassVar, NotRequired, TypedDict, cast, override
from unittest import mock

# Each function imports the admission, copies and memory helpers that it uses.
# Tests that use only the stubs or the process helpers load none of them.
from scripts.lib.release_waiter import RELEASE_CHANGES, LocalReleaseEvents, local_release_waiter
from scripts.lib import inotify
from scripts.lib.process_supervisor import ManagedProcess, launch as launch_process
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.shell_test_support import shell_functions
from scripts.direct.verify_machine_pin_test_support import machine_pin

if TYPE_CHECKING:
    from scripts.build_queue import admission_protocol as wire, admission_service as service, placement


VERIFY = Path(__file__).with_name("verify.sh")


_REACHABLE_SSH_STUB = b'''#!/bin/sh
for command do :; done
case "$command" in
    *'mac_queue_run.py hold-offload-folder '*) exec "${0%/*}/fixed-folder-holder" "$command" ;;
    *'select_leftovers()'*"printf 'leftovers=%s\\nrc=0\\n'"*) printf 'leftovers=0\\nrc=0\\n'; exit 0 ;;
esac
printf "free_gib=1000\\nhost=test-mac\\nrc=0\\n"
'''

FIXED_FOLDER_HOLDER = '''
import os
from pathlib import Path
import shlex
import sys
from unittest.mock import patch

from scripts.agents import remote
from scripts.mac_test import mac_queue_worker

*settings, _, _, _, machine, repository, unit, record = shlex.split(sys.argv[1])
os.environ.update(setting.split("=", 1) for setting in settings)
with patch.object(remote, "this_machine", return_value="mac"):
    sys.exit(mac_queue_worker.hold_offload_folder(machine, repository, unit, Path(record)))
'''


def fake_mac_berth_install(test: unittest.TestCase) -> None:
    """Return a successful install for the private admission service."""
    from scripts.mac_test import offload

    _ = test.enterContext(mock.patch.object(offload, "refresh_cargo_berth", return_value=""))


def start_berth_install_on_fake_mac_answer(server: service.AdmissionServer) -> None:
    """Start the install when the private provider reports an available Mac."""
    from scripts.build_queue import admission_service as service, placement
    from scripts.build_targets import target_config
    from scripts.mac_test import eligibility

    probe = server.host_probe

    def read(key: placement.HostEvidenceKey) -> placement.HostEvidence:
        evidence = probe(key)
        if (key.destination.provider == "mac" and key.destination.target == "mac"
                and isinstance(evidence, placement.FreshHostEvidence)
                and isinstance(evidence.eligibility, placement.AllowedHost)
                and server.mac_berth_return is not None):
            configuration = service.ProviderConfiguration()
            target = configuration.target("mac", key.settings)
            if isinstance(target, target_config.SshTarget):
                settings = eligibility.probe_settings(configuration.read(target.settings),
                                                      configuration.read("build_targets"))
                server._start_mac_berth_install(settings, claude_head="fixture")  # pyright: ignore[reportPrivateUsage]
        return evidence

    server.host_probe = read


def drop_released_mac_claim(reader: service.HostEvidenceReader, claim: placement.ProviderClaimReference) -> None:
    from scripts.build_queue import placement
    from scripts.build_queue.admission_test_support import PrivateHostEvidence

    worker, key = reader.worker, reader.key
    with worker.lock:
        cached = worker.observations.get(key)
        if isinstance(cached, placement.FreshHostEvidence):
            updated = replace(cached,
                claims=tuple(held for held in cached.claims if held.reference != claim),
                cleanup_claims=tuple(held for held in cached.cleanup_claims if held.reference != claim),
                executions=tuple(execution for execution in cached.executions if execution[0] != claim))
            if isinstance(updated, PrivateHostEvidence) and updated.holder_claim == claim:
                updated = replace(updated, holder=placement.ResourceHolderUnknown(),
                    holder_claim=placement.NoProviderClaim(), provider_diagnostic=placement.NO_PROVIDER_DIAGNOSTIC)
            if updated != cached:
                worker.observations[key] = updated
        if key in worker.subscriptions:
            # Discard probes that started before the claim release.
            worker.subscriptions[key] = object()
            worker.due[key] = float("-inf")
            worker.requested.set()


def invoke_mac_claim(arguments: list[str], environment: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run the real claim CLI; its copy signals still cross the process boundary."""
    from scripts.mac_test import mac_test
    from scripts.production.cli_fixture import invoke_cli
    return invoke_cli(mac_test, mac_test.main, arguments, environment, cwd)


def stub_build_tool_path(directory: Path) -> str:
    """Use private build stubs and direct links to shell tools."""
    for name in (
        "bash", "sh", "python3", "git", "awk", "sed", "grep", "tee", "date",
        "sleep", "mktemp", "dirname", "basename", "cat", "head", "uname", "tr",
        "cut", "find", "xargs", "ps", "kill", "readlink", "stat", "mkdir", "rm",
        "mv", "cp", "tar", "sort", "wc", "touch", "env", "chmod", "id", "hostname",
        "flock", "timeout", "seq", "tail", "realpath", "perl", "nproc", "getconf",
        "lscpu", "du", "df", "journalctl", "which", "setsid", "ln", "printf",
        "cmp", "rmdir", "true", "false", "install", "readelf", "file", "sha256sum", "shasum",
    ):
        target = directory / name
        source = shutil.which(name)
        if source and not target.exists():
            if name == "sleep":
                # Other verify fixtures replace sleep by writing it directly.
                _ = target.write_text(f'#!/bin/sh\nexec {shlex.quote(source)} "$@"\n')
                target.chmod(0o755)
            else:
                target.symlink_to(source)
    for name in (
        "cargo", "rustc", "rustdoc", "rustup", "nextest", "cargo-nextest",
        "clippy-driver", "cargo-clippy", "rustfmt", "cargo-fmt", "cargo-mend",
        "sccache", "cc", "gcc", "clang", "c++", "g++", "clang++", "make",
        "cmake", "ninja", "ld", "lld", "ar",
    ):
        target = directory / name
        if not target.exists():
            _ = target.write_text('#!/bin/sh\necho "Unexpected build tool: $0" >&2\nexit 99\n')
            target.chmod(0o755)
    return str(directory)


def processes_carrying(marker: str) -> set[int]:
    """Live processes, other than this one, whose environment holds `marker`; a zombie's reads empty."""
    # Each fixture test scans every process at least once. Plain paths and a substring
    # check before the split make a scan of 1,300 processes cost 17 ms, not 54 ms.
    needle = marker.encode()
    found: set[int] = set()
    try:
        names = os.listdir("/proc")
    except OSError:
        return found
    own = os.getpid()
    for name in names:
        if not name.isdigit() or int(name) == own:
            continue
        try:
            with open(f"/proc/{name}/environ", "rb") as stream:
                environment = stream.read()
        except OSError:
            continue
        if needle in environment and needle in environment.split(b"\0"):
            found.add(int(name))
    return found


def wait_for_marker_exit(marker: str, timeout: float, *, guardian: int = 0) -> set[int]:
    """Wait for marked processes to exit. Return survivors without a signal."""
    deadline = time.monotonic() + timeout
    while children := processes_carrying(marker) - {guardian}:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return processes_carrying(marker)
        descriptors: list[int] = []
        poll_exits = False
        try:
            for pid in children:
                try:
                    descriptors.append(os.pidfd_open(pid))
                except ProcessLookupError:
                    pass
                except AttributeError:
                    poll_exits = True
                except OSError as error:
                    if error.errno not in (errno.ENOSYS, errno.ENOTSUP, errno.EPERM):
                        raise
                    poll_exits = True
            if descriptors:
                _ = select.select(descriptors, [], [], min(0.01, remaining) if poll_exits else remaining)
            elif poll_exits:
                time.sleep(min(0.01, remaining))
        finally:
            for descriptor in descriptors:
                os.close(descriptor)
    # The last scan found no process, so a second scan adds only its cost.
    return set()


def reap(marker: str, *, guardian: int = 0) -> dict[int, str]:
    """Kill marked processes except the specified guardian.

    verify.sh runs each step in its own process group and its step owner in
    its own session, so a kill of verify's group leaves the step's tree
    running under init. A stopped process cannot fork or exit, so stopping
    each one found until a scan finds no new one catches the whole tree.
    """
    stopped: dict[int, str] = {}
    while fresh := processes_carrying(marker) - stopped.keys() - {guardian}:
        for pid in fresh:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGSTOP)
            try:
                arguments = (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0")
                stopped[pid] = shlex.join(os.fsdecode(word) for word in arguments if word)
            except OSError as error:
                stopped[pid] = f"command unavailable: {error}"
    for pid in stopped:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
    deadline = time.monotonic() + TEST_HANG_GUARD_SECS
    for pid in stopped:
        try:
            descriptor = os.pidfd_open(pid)
        except ProcessLookupError:
            continue
        try:
            _ = select.select([descriptor], [], [], max(0, deadline - time.monotonic()))
        finally:
            os.close(descriptor)
    return stopped


@dataclass(frozen=True)
class HoldRecorderStart:
    """Track a recorder thread until its start call finishes."""

    thread: threading.Thread
    finished: threading.Event


@contextmanager
def hold_recorder_exits(timeout: float = TEST_HANG_GUARD_SECS) -> Generator[None, None, None]:
    """Wait for hold recorders before their fixture environment is restored."""
    from scripts.lib.helper_tree_test_support import verify_test_environment

    children: list[subprocess.Popen[bytes]] = []
    starts: list[HoldRecorderStart] = []
    launch = cast(Callable[..., subprocess.Popen[bytes]], subprocess.Popen)
    start = threading.Thread.start

    def launch_owned(args: object, *arguments: object, **options: object) -> subprocess.Popen[bytes]:
        if isinstance(args, list) and cast(Sequence[object], args)[2:3] == ["hold-event"]:
            environment = verify_test_environment()
            environment["BUILDLOG_DIR"] = os.environ["BUILDLOG_DIR"]
            options["env"] = environment
            process = launch(args, *arguments, **options)
            children.append(process)
            return process
        return launch(args, *arguments, **options)

    def start_owned(thread: threading.Thread) -> None:
        if thread.name != "hold-event-recorder":
            start(thread)
            return
        recorder = HoldRecorderStart(thread, threading.Event())
        starts.append(recorder)
        try:
            start(thread)
        finally:
            recorder.finished.set()

    with mock.patch.object(subprocess, "Popen", side_effect=launch_owned), \
         mock.patch.object(threading.Thread, "start", start_owned):
        try:
            yield
        finally:
            timed_out = False
            for recorder in starts:
                deadline = time.monotonic() + timeout
                if not recorder.finished.wait(timeout=max(0, deadline - time.monotonic())):
                    timed_out = True
                    continue
                if recorder.thread.ident is None:
                    timed_out = True
                    continue
                recorder.thread.join(timeout=max(0, deadline - time.monotonic()))
                timed_out |= recorder.thread.is_alive()
            if timed_out:
                for process in children:
                    if process.poll() is None:
                        process.terminate()
                for process in children:
                    if process.poll() is None:
                        process.kill()
                    _ = process.wait()
                for recorder in starts:
                    if recorder.thread.ident is not None:
                        recorder.thread.join()
                raise AssertionError("fixture hold recorder never exited")


class CargoEvent(TypedDict):
    args: list[str]
    token_held: bool
    token_holder: NotRequired[str]
    coordinator: NotRequired[str]


class RunnerEvent(TypedDict):
    args: list[str]
    token_held: bool
    at: float
    clock: NotRequired[str]


class RoutingEvent(TypedDict):
    command: str
    status: int
    at: float
    pid: int


class RoutingRecord(TypedDict):
    target: str
    hold_wait_s: float
    mem_wait_s: str
    copy: str
    copy_s: str
    copy_count: str
    copy_natedev_s: str


class CallRecord(TypedDict):
    kind: str
    command: str
    outcome: str
    status: int | None
    token_wait_s: int
    mac: str
    mac_reason: str
    mac_holder: str
    local_reason: str
    mac_s: float | None


class BusyClaimRecord(TypedDict):
    claim_id: str
    episode: str
    attempt: str
    submitting_session: str
    pid: int
    proc_start: str
    what: str
    worktree: str
    since: str


class CargoTargetMetadata(TypedDict):
    name: str
    kind: list[str]
    test: bool
    src_path: str


class CargoPackageMetadata(TypedDict):
    name: str
    id: str
    features: dict[str, list[str]]
    manifest_path: str
    dependencies: list[dict[str, str]]
    targets: list[CargoTargetMetadata]


class CargoMetadata(TypedDict):
    workspace_root: str
    workspace_members: list[str]
    packages: list[CargoPackageMetadata]


CARGO_STUB = r'''
from __future__ import annotations


import json
import os
from pathlib import Path
import sys

arguments = sys.argv[1:]
if tuple(arguments) in (("mend", "--version"), ("+nightly", "fmt", "--version"), ("clippy", "--version")):
    print("cargo fixture 1.0")
    raise SystemExit(0)
event = {
    "args": arguments,
    "token_holder": Path(os.environ["TEST_TOKEN_RECORD"]).read_text().strip() if Path(os.environ["TEST_TOKEN_RECORD"]).exists() else "",
    "coordinator": os.environ.get("BUILDLOG_HOLD_PID", ""),
    "token_held": (Path(os.environ["TEST_TOKEN_RECORD"]).exists()
                   and Path(os.environ["TEST_TOKEN_RECORD"]).read_text().strip() == os.environ.get("BUILDLOG_HOLD_PID", "")),
}
with Path(os.environ["TEST_CARGO_EVENTS"]).open("a", encoding="utf-8") as output:
    output.write(json.dumps(event) + "\n")

if arguments[:1] == ["metadata"]:
    print(os.environ["TEST_METADATA"])
    raise SystemExit(0)
if arguments[:2] == ["nextest", "--version"]:
    raise SystemExit(0)
if arguments[:2] == ["nextest", "run"] and os.environ.get("TEST_CARGO_HOLD") == "1":
    # Hold Cargo in compilation until the test releases it or Verify stops it.
    root = Path(os.environ["TEST_RUNNER_STATE"])
    print("   Compiling sample v0.1.0", flush=True)
    (root / "cargo-compiling.new").write_text(f"{os.getpid()}\n", encoding="utf-8")
    os.replace(root / "cargo-compiling.new", root / "cargo-compiling")
    with open(Path(os.environ["TEST_WAIT_HELPER"]).resolve().parents[2] / "scripts/lib/package_root.py") as package_root: exec(package_root.read(), {"__file__": package_root.name})
    from scripts.direct.wait_for_test_state import wait_for_file
    wait_for_file(root / "cargo-release")
    if os.environ.get("TEST_CARGO_STARTING", "1") == "1":
        print("     Starting 1 test", flush=True)
    (root / "cargo-finished").touch()
if arguments[:2] == ["nextest", "run"]:
    raise SystemExit(int(os.environ.get("TEST_LOCAL_STATUS", "0")))
raise SystemExit(0)
'''


def install_fixed_cargo(path: Path) -> None:
    """Install shell replies for an unchanged Python Cargo stub."""
    from scripts.lib.checkout_test_support import python_tool_source

    python_source = python_tool_source(CARGO_STUB)
    if path.read_text(encoding="utf-8") != python_source:
        return
    fallback = path.with_name(path.name + "-python")
    _ = fallback.write_text(python_source, encoding="utf-8")
    fallback.chmod(0o755)
    script = r'''#!/bin/sh
python_reply() {
    exec PYTHON FALLBACK "$@"
}
if [ "$#" = 2 ]; then
    case "$1:$2" in
        mend:--version|clippy:--version) printf 'cargo fixture 1.0\n'; exit 0 ;;
    esac
fi
if [ "$#" = 3 ] && [ "$1:$2:$3" = '+nightly:fmt:--version' ]; then
    printf 'cargo fixture 1.0\n'
    exit 0
fi
if [ "${TEST_CARGO_LINT_PROOF:-}" = 1 ]; then
    case "${1:-}" in
        mend|clippy) python_reply "$@" ;;
    esac
fi
if [ "${1:-}:${2:-}" = nextest:run ] && [ "${TEST_CARGO_HOLD:-}" = 1 ]; then
    python_reply "$@"
fi
token_exists=0
token_holder=''
if [ -e "$TEST_TOKEN_RECORD" ]; then
    token_exists=1
    read -r token_holder < "$TEST_TOKEN_RECORD" || true
fi
coordinator=${BUILDLOG_HOLD_PID-}
original_locale=${LC_ALL-}
locale_was_set=${LC_ALL+x}
LC_ALL=C
for argument in "$@" "$token_holder" "$coordinator"; do
    case "$argument" in
        *[!\ -~]*)
            if [ "$locale_was_set" = x ]; then LC_ALL=$original_locale; else unset LC_ALL; fi
            python_reply "$@"
            ;;
    esac
done
json_quote() {
    argument=$1
    quoted=''
    while [ -n "$argument" ]; do
        remaining=${argument#?}
        character=${argument%"$remaining"}
        case "$character" in
            '"'|'\') quoted=$quoted\\$character ;;
            *) quoted=$quoted$character ;;
        esac
        argument=$remaining
    done
}
arguments=''
separator=''
for argument do
    json_quote "$argument"
    arguments=$arguments$separator\"$quoted\"
    separator=', '
done
json_quote "$token_holder"
token_json=$quoted
json_quote "$coordinator"
coordinator_json=$quoted
token_held=false
if [ "$token_exists" = 1 ] && [ "$token_holder" = "$coordinator" ]; then token_held=true; fi
printf '{"args": [%s], "token_holder": "%s", "coordinator": "%s", "token_held": %s}\n' \
    "$arguments" "$token_json" "$coordinator_json" "$token_held" >> "$TEST_CARGO_EVENTS" || exit 1
if [ "${1:-}" = metadata ]; then
    printf '%s\n' "$TEST_METADATA"
    exit 0
fi
if [ "${1:-}:${2:-}" = nextest:run ]; then exit "${TEST_LOCAL_STATUS:-0}"; fi
exit 0
'''
    _ = path.write_text(script.replace("PYTHON FALLBACK", f"{shlex.quote(sys.executable)} {shlex.quote(str(fallback))}"),
                        encoding="utf-8")
    path.chmod(0o755)


GIT_STUB = r'''#!/bin/bash
has() { local word; for word in "$@"; do [[ "$word" == "$wanted" ]] && return 0; done; return 1; }
wanted=check-ignore
if has "$@"; then
    case "${!#}" in target/*) exit 0 ;; *) exit 1 ;; esac
fi
wanted=rev-parse
if has "$@"; then
    wanted='HEAD^{tree}'
    if has "$@"; then printf 'fixed-tree\n'; exit 0; fi
    wanted=--show-toplevel
    if has "$@"; then
        wanted=--git-common-dir
        if has "$@"; then
            printf '%s\n' "$PACKAGE_ROOT/.git" "$PACKAGE_ROOT"
            wanted=--abbrev-ref
            if has "$@"; then printf 'main\n'; fi
        else
            printf '%s\n' "$PACKAGE_ROOT"
        fi
        exit 0
    fi
    wanted=--short
    if has "$@"; then printf 'abc1234\n'; exit 0; fi
fi
wanted=ls-files
if has "$@"; then
    wanted=--others
    if ! has "$@"; then printf 'Cargo.toml\0'; fi
    exit 0
fi
wanted=--max-parents=0
if has "$@"; then printf '%s\n' "${TEST_ROOT_COMMIT:?}"; exit 0; fi
for wanted in status diff ls-tree; do if has "$@"; then exit 0; fi; done
exit 1
'''


RUSTC_STUB = r'''#!/bin/bash
if [[ $# == 1 && $1 == -vV ]]; then
    printf 'rustc 1.90.0\nhost: x86_64-unknown-linux-gnu\n'
elif [[ $# == 1 && $1 == -V ]]; then
    printf 'rustc 1.90.0\n'
else
    exit 1
fi
'''


ASSIGNED_RUNNER_SETUP = rf'''
if "--assignment-file" in arguments:
    import atexit
    import io
    import uuid
    from contextlib import redirect_stdout

    with open(Path(os.environ["TEST_REAL_RECORD"]).resolve().parents[2] / "scripts/lib/package_root.py") as package_root:
        exec(package_root.read(), {{"__file__": package_root.name}})
    from scripts.build_queue import admission_client, admission_protocol as wire, execution_identity, placement
    from scripts.mac_test import mac_test as assigned_mac_test, claim_state
    from scripts.lib import process_start

    assignment = admission_client.read_assignment(Path(arguments[arguments.index("--assignment-file") + 1])).assignment
    claim_args = assigned_mac_test.CliArguments()
    claim_args.pid, claim_args.worktree = os.getpid(), arguments[arguments.index("--repo-root") + 1]
    claim_args.target, claim_args.remote = assignment.destination.target, assignment.destination.host
    claim_args.what, claim_args.copy = "nextest sample", "--copy" in arguments
    if "--claim-owner-pid" in arguments:
        claim_args.from_pid = int(arguments[arguments.index("--claim-owner-pid") + 1])
    for field in ("claim_id", "episode", "attempt"):
        flag = "--" + field.replace("_", "-")
        if flag in arguments:
            setattr(claim_args, field, arguments[arguments.index(flag) + 1])
    paths = claim_state.state_paths(claim_args.target)
    with redirect_stdout(io.StringIO()):
        claim_status = assigned_mac_test.command_claim(claim_args, paths, watch_claim=False,
            session=assignment.session, assignment=assignment)
    if claim_status == claim_state.MAC_HISTORY_KEY_UNAVAILABLE_STATUS:
        from scripts.mac_test import offload

        reason = claim_state.MAC_HISTORY_KEY_UNAVAILABLE
        status = offload.write_result(offload.DeclinedMacRun(reason, 0), offload.ResultFile(result))
        try:
            _ = admission_client.cancel_placement(wire.CancelPlacement(uuid.uuid4().hex, assignment.episode, assignment.owner, reason))
        except wire.AdmissionUnavailable as error:
            print(f"fixture cancellation failed: {{error}}", file=sys.stderr, flush=True)
        raise SystemExit(status)
    if claim_status != 0:
        raise SystemExit(75)
    held, = [held for held in claim_state.read_claims(paths) if held.record["pid"] == os.getpid()]
    identity = claim_state.claim_identity(held.record)
    reference = placement.ProviderClaimReference(assignment.destination.provider, assignment.destination.target,
        assignment.destination.scope, identity.claim_id, identity.episode, identity.attempt)
    start = process_start.process_start(os.getpid())
    assert isinstance(start, process_start.Started)
    holder = placement.ClaimHolderIdentity(assignment.owner.host, os.getpid(), start.start)
    permission_deadline = time.monotonic() + {TEST_HANG_GUARD_SECS}
    while True:
        permission = admission_client.consume_permission(wire.ConsumePermission(uuid.uuid4().hex, assignment, reference, holder))
        if isinstance(permission, wire.FirstAuthorization):
            break
        if not isinstance(permission.permission, placement.PermissionAvailable):
            print("fixture authorization refused: " + permission.reason, file=sys.stderr, flush=True)
            raise SystemExit(75)
        if time.monotonic() >= permission_deadline:
            print("fixture authorization timed out: " + permission.reason, file=sys.stderr, flush=True)
            raise SystemExit(75)
        time.sleep(0.05)
    with (root / "authorized-executions").open("a") as output:
        output.write(assignment.attempt + "\n")

    fixture_outcome = placement.AttemptOutcomeUnavailable("the execution has not settled")
    fixture_evidence = execution_identity.ExecutionEvidenceUnavailable("the execution has not settled", time.time())
    fixture_cleanup_confirmed = False

    def finish_assigned() -> None:
        settled = fixture_cleanup_confirmed
        if settled:
            release = assigned_mac_test.CliArguments()
            release.pid, release.target = os.getpid(), assignment.destination.target
            release.claim_id, release.episode, release.attempt = identity.claim_id, identity.episode, identity.attempt
            with redirect_stdout(io.StringIO()):
                status = assigned_mac_test.command_release(release, paths)
            settled = status == 0 and not any(claim_state.claim_identity(held.record) == identity
                                             for held in claim_state.read_claims(paths))
        admission_client.report_execution(wire.ExecutionReport(uuid.uuid4().hex, assignment, reference,
            fixture_evidence, fixture_outcome,
            placement.DispatchPathSettled() if settled else placement.DispatchPathPending("the private runner has unresolved work")))

    atexit.register(finish_assigned)

'''


RUNNER_STUB = r'''
from __future__ import annotations


import json
import os
from pathlib import Path
import signal
import sys
import time

arguments = sys.argv[1:]
root = Path(os.environ["TEST_RUNNER_STATE"])
result = Path(arguments[arguments.index("--result") + 1])

''' + ASSIGNED_RUNNER_SETUP + r'''
if "--assignment-file" in arguments:
    fixture_outcome = placement.PrelaunchRefused("runner")
    fixture_evidence = execution_identity.ExecutionNotStarted()
    fixture_cleanup_confirmed = True
if "--copy" in arguments:
    # A Mac copy started by copy_watch.py. With TEST_COPY_CLAIM (mac_test.py)
    # it holds a real copy claim; with TEST_COPY_WAIT=1 it waits for
    # copy-release or SIGTERM; then it writes TEST_COPY_MAC and exits
    # TEST_COPY_STATUS. SIGTERM releases the claim and exits 143.
    import subprocess

    mac_test = "" if "--assignment-file" in arguments else os.environ.get("TEST_COPY_CLAIM", "")
    claimed = False
    claim_identity = ["--claim-id", f"copy-claim-{os.getpid()}", "--episode", f"copy-episode-{os.getpid()}",
                      "--attempt", f"copy-attempt-{os.getpid()}"]

    def release_copy_claim() -> None:
        if claimed:
            subprocess.run([sys.executable, mac_test, "release", "--pid", str(os.getpid()), *claim_identity],
                           check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop_copy(signal_number: int, _frame: object) -> None:
        global fixture_outcome
        if "--assignment-file" in arguments:
            fixture_outcome = placement.AttemptDeclined("busy")
        release_copy_claim()
        # Renamed into place, so the test never reads it half written.
        (root / "copy-signal.tmp").write_text(str(signal_number), encoding="utf-8")
        os.replace(root / "copy-signal.tmp", root / "copy-signal")
        raise SystemExit(128 + signal_number)

    signal.signal(signal.SIGTERM, stop_copy)
    if mac_test:
        claim = subprocess.run(
            [sys.executable, mac_test, "claim", "--copy", "--pid", str(os.getpid()), "--what", "nextest sample",
             "--worktree", arguments[arguments.index("--repo-root") + 1], *claim_identity],
            check=False, capture_output=True, text=True)
        if claim.returncode != 0:
            print("copy claim failed: " + claim.stdout + claim.stderr, file=sys.stderr, flush=True)
            raise SystemExit(99)
        claimed = True
    with (root / "copy-events.jsonl").open("a", encoding="utf-8") as output:
        output.write(json.dumps(arguments) + "\n")
    # Renamed into place, so the test never reads it before the pid is written.
    (root / "copy-started.tmp").write_text(str(os.getpid()), encoding="utf-8")
    os.replace(root / "copy-started.tmp", root / "copy-started")
    if os.environ.get("TEST_COPY_WAIT") == "1":
        with open(Path(os.environ["TEST_WAIT_HELPER"]).resolve().parents[2] / "scripts/lib/package_root.py") as package_root: exec(package_root.read(), {"__file__": package_root.name})
        from scripts.direct.wait_for_test_state import wait_for_file
        wait_for_file(root / "copy-release")
    if "--assignment-file" in arguments:
        fixture_outcome = placement.AttemptCompleted(int(os.environ.get("TEST_COPY_STATUS", "1")))
        fixture_evidence = execution_identity.ExecutionEvidenceUnavailable("the private command has ended", time.time())
    result.write_text("mac=" + os.environ.get("TEST_COPY_MAC", "failed") + "\nreason=\nseconds="
                      + os.environ.get("TEST_COPY_SECONDS", "2.5") + "\n", encoding="utf-8")
    release_copy_claim()
    raise SystemExit(int(os.environ.get("TEST_COPY_STATUS", "1")))

event = {
    "args": arguments,
    "token_holder": Path(os.environ["TEST_TOKEN_RECORD"]).read_text().strip() if Path(os.environ["TEST_TOKEN_RECORD"]).exists() else "",
    "coordinator": os.environ.get("BUILDLOG_HOLD_PID", ""),
    "token_held": (Path(os.environ["TEST_TOKEN_RECORD"]).exists()
                   and Path(os.environ["TEST_TOKEN_RECORD"]).read_text().strip() == os.environ.get("BUILDLOG_HOLD_PID", "")),
    "at": time.monotonic(),
    "clock": Path(os.environ["TEST_ROUTING_CLOCK"]).read_text() if os.environ.get("TEST_ROUTING_CLOCK") else "",
}
with (root / "runner-events.jsonl").open("a", encoding="utf-8") as output:
    output.write(json.dumps(event) + "\n")
(root / "runner-started").write_text("started\n", encoding="utf-8")
forwarded_names = [arguments[index + 1] for index, word in enumerate(arguments) if word == "--env"]
(root / "forwarded-environment.json").write_text(json.dumps({name: os.environ.get(name) for name in forwarded_names}))

attempt = len((root / "runner-events.jsonl").read_text().splitlines())
last_decline = arguments[arguments.index("--last-decline") + 1] if "--last-decline" in arguments else ""

def decline(reason: str, seconds: str) -> None:
    global fixture_outcome, fixture_evidence
    if "--assignment-file" in arguments:
        fixture_outcome = (placement.AttemptDeclined(reason) if reason in ("no_tests", "lost")
                           else placement.PrelaunchRefused(reason))
        fixture_evidence = execution_identity.ExecutionNotStarted()
    refusal = root / "placement-refusal.json"
    ready = refusal.with_suffix(".ready")
    ready.write_text(json.dumps({"reason": reason or "runner", "attempt": attempt,
                                "target": assignment.destination.target if "--assignment-file" in arguments else "mac"}))
    os.replace(ready, refusal)
    holder = "holder=" + os.environ.get("TEST_RUNNER_HOLDER", "other tests") + "\n" if reason == "busy" else ""
    result.write_text("mac=declined\nreason=" + reason + "\nseconds=" + seconds + "\n" + holder)
    if reason not in ("busy", "blocked") or reason != last_decline:
        print("claim diagnostic: " + reason, file=sys.stderr, flush=True)
        print("mac_test: not running on the Mac (" + reason + ")", flush=True)

if os.environ.get("TEST_RUNNER_BUSY_UNTIL") and not Path(os.environ["TEST_RUNNER_BUSY_UNTIL"]).exists():
    reason_file = root / "busy-reason"
    reason = reason_file.read_text().strip() if reason_file.exists() else os.environ.get("TEST_RUNNER_BUSY_REASON", "busy")
    decline(reason, os.environ.get("TEST_DECLINED_RETRY_SECONDS", "0") if attempt > 1 else "0")
    raise SystemExit(75)
if attempt > 1 and os.environ.get("TEST_RUNNER_PAUSE_RETRY") == "1":
    (root / "retry-running").write_text("running\n")
    with open(Path(os.environ["TEST_WAIT_HELPER"]).resolve().parents[2] / "scripts/lib/package_root.py") as package_root: exec(package_root.read(), {"__file__": package_root.name})
    from scripts.direct.wait_for_test_state import wait_for_file
    wait_for_file(root / "continue-retry")

if os.environ.get("TEST_RUNNER_HOLD") == "1":
    def stop(signum: int, _frame: object) -> None:
        global fixture_outcome
        if "--assignment-file" in arguments:
            fixture_outcome = placement.AttemptCancelled("the private runner stopped")
        (root / "runner-signal").write_text(str(signum), encoding="utf-8")
        raise SystemExit(128 + signum)

    for signal_number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signal_number, stop)
    # Publish readiness only after every forwarded signal has a handler.
    (root / "runner-signals-ready").write_text("ready\n", encoding="utf-8")
    while True:
        signal.pause()

mode = os.environ.get("TEST_RUNNER_MAC", "declined")
reason = os.environ.get("TEST_RUNNER_REASON", "")
runner_status = int(os.environ.get("TEST_RUNNER_STATUS", "75"))
fix = ""
answer = root / "runner-answer"
if answer.exists():
    mode, reason, status_text = answer.read_text().splitlines()
    runner_status = int(status_text)
# runner-answer-<verb> answers one verb: mode, reason, status, then an optional fix= word.
verb_answer = root / ("runner-answer-" + (arguments[arguments.index("--verb") + 1] if "--verb" in arguments else ""))
if verb_answer.exists():
    mode, reason, status_text, *fix_words = verb_answer.read_text().splitlines()
    runner_status = int(status_text)
    fix = fix_words[0] if fix_words else ""
if "--assignment-file" in arguments:
    if (mode == "passed" and runner_status == 0) or (mode == "failed" and runner_status not in (0, 75)):
        fixture_outcome = placement.AttemptCompleted(runner_status)
        fixture_evidence = execution_identity.ExecutionEvidenceUnavailable("the private command has ended", time.time())
    elif mode == "lost":
        fixture_outcome = placement.AttemptDeclined("lost")
        fixture_evidence = execution_identity.ExecutionEvidenceUnavailable("the private command has ended", time.time())
if mode in ("passed", "failed", "lost"):
    print("mac_test: running on the Mac (macOS, host Mac); tree copied in 0.0 s", flush=True)
if mode == "none":
    result.unlink(missing_ok=True)
elif mode == "empty":
    result.write_text("", encoding="utf-8")
elif mode == "directory":
    result.unlink(missing_ok=True)
    result.mkdir()
else:
    result.write_text(
        "mac=" + mode + "\n"
        + "reason=" + reason + "\n"
        + "seconds=" + os.environ.get("TEST_RUNNER_SECONDS", "3.25") + "\n"
        + ("fetch=" + os.environ["TEST_RUNNER_FETCH"] + "\n" if "TEST_RUNNER_FETCH" in os.environ else "")
        + ("fix=" + fix + "\n" if fix else ""),
        encoding="utf-8",
    )
if mode == "declined":
    decline(reason, os.environ.get("TEST_RUNNER_SECONDS", "3.25"))
output = os.environ.get("TEST_RUNNER_OUTPUT", "")
if output and not (mode == "declined" and last_decline in ("busy", "blocked") and last_decline == os.environ.get("TEST_RUNNER_REASON", "")):
    print(output, flush=True)
raise SystemExit(runner_status)
'''


# The targets and record wrappers have a top-level main, so verify_helper runs them inside its process.
# Each loads its real program once for each process, as verify_helper loads build_targets.py and record.py.
TARGETS_WRAPPER = r'''
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
from types import ModuleType

with open(Path(os.environ["TEST_REAL_TARGETS"]).resolve().parents[2] / "scripts/lib/package_root.py") as package_root: exec(package_root.read(), {"__file__": package_root.name})
from scripts.lib.atomic_file import write_text_atomic

REAL_TARGETS: dict[Path, ModuleType] = {}


def real_targets() -> object:
    path = Path(os.environ["TEST_REAL_TARGETS"])
    if path not in REAL_TARGETS:
        specification = importlib.util.spec_from_file_location("fixture_build_targets", path)
        assert specification is not None and specification.loader is not None
        module = importlib.util.module_from_spec(specification)
        sys.modules[specification.name] = module
        specification.loader.exec_module(module)
        REAL_TARGETS[path] = module
    try:
        return REAL_TARGETS[path].main() or 0
    except SystemExit as result:
        return result.code or 0


def main() -> object:
    command = sys.argv[1]
    root = Path(os.environ["TEST_RUNNER_STATE"])
    if command == "wait-local":
        write_text_atomic(root / "local-wait-args", json.dumps(sys.argv[2:]))
    if command == "wait-local" and os.environ.get("TEST_LOCAL_WAIT_SECONDS") and not (root / "local-wait-added").exists():
        with Path(os.environ["BUILDLOG_HOLD_WAIT_FILE"]).open("a") as output:
            output.write(os.environ["TEST_LOCAL_WAIT_SECONDS"] + "\n")
        write_text_atomic(root / "local-wait-added", "added\n")
    status = real_targets()
    event = {"command": command, "status": status, "at": time.monotonic(),
             "pid": int(sys.argv[sys.argv.index("--pid") + 1]) if "--pid" in sys.argv else 0}
    with (root / "routing-events.jsonl").open("a") as output:
        output.write(json.dumps(event) + "\n")
    if command == "register-local" and status == 10:
        write_text_atomic(root / "registered", "registered\n")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
'''


SLEEP_STUB = r'''#!/bin/sh
# Record the requested interval; only explicit routing gates block this fixture.
root=$TEST_RUNNER_STATE
count_events() {
    count=0
    if [ -s "$1" ]; then
        while IFS= read -r line; do count=$((count + 1)); done < "$1"
    fi
}
if [ "${TEST_PROVIDER_ROUTE_POLL_GATES:-0}" = 1 ]; then
    if [ "$1" != "${BUILD_TARGETS_POLL_S:-15}" ]; then
        exec "$TEST_REAL_SLEEP" "$@"
    fi
    count_events "$root/runner-events.jsonl"
    attempts=$count
    count_events "$root/sleep-events"
    if [ "$attempts" -le "$count" ]; then exit 0; fi
fi
if [ "${TEST_ROUTE_SLEEP_AFTER_RUNNER:-0}" = 1 ] && [ ! -s "$root/runner-events.jsonl" ]; then
    exit 0
fi
printf '%s\n' "$1" >> "$root/sleep-events"
gate=""
if [ "${TEST_STEP_ROUTING_SLEEP:-0}" = 1 ]; then
    count_events "$root/sleep-events"
    step=$count
    printf 'sleeping\n' > "$root/routing-sleep"
    printf 'sleeping\n' > "$root/routing-sleep-$step"
    gate="$root/continue-sleep-$step"
elif [ "${TEST_PAUSE_ROUTING_SLEEP:-0}" = 1 ]; then
    printf 'sleeping\n' > "$root/routing-sleep"
    gate="$root/continue-sleep"
fi
if [ -n "$gate" ]; then
    exec "$TEST_REAL_PYTHON" "$TEST_WAIT_HELPER" "$gate"
fi
'''


# verify runs this check through Python; replace its process with the shell sleep stand-in,
# which sleeps the poll interval and then wakes the call (exit 0), so both entry paths share one record.
ROUTING_WAIT_STUB = r'''import os
os.execv("/bin/sh", ["sh", os.environ["TEST_ROUTING_SLEEP_SCRIPT"], os.environ.get("BUILD_TARGETS_POLL_S", "15")])
'''


MAC_GIVE_BACK_STUB = f'''
import sys

if sys.argv[1:2] == ["give-back"]:
    import runpy

    runpy.run_path({str(VERIFY.parent.parent / "mac_test/mac_test.py")!r}, run_name="__main__")
'''


# mac_test.py free-now as verify.sh asks it: busy while the runner stub's
# TEST_RUNNER_BUSY_UNTIL file is missing, so both answer alike. With
# TEST_FREE_NOW_ONCE, it answers free once, when that file exists, and busy
# after; a call after that one free answer writes free-now-after-leave.
# TEST_FREE_NOW_FREE=1 answers free always, so each routing pass tries a claim
# that may still decline. Each call's words after the settings path go to
# free-now-roots.
FREE_NOW_STUB = MAC_GIVE_BACK_STUB + r'''
import os
from pathlib import Path

root = Path(os.environ["TEST_RUNNER_STATE"])
with (root / "free-now-roots").open("a") as output:
    output.write(" ".join(sys.argv[4:]) + "\n")
assert sys.argv[1:3] == ["free-now", "--settings"] and Path(sys.argv[3]).is_file(), sys.argv
with (root / "free-now-events").open("a") as output:
    output.write(sys.argv[3] + "\n")
once = os.environ.get("TEST_FREE_NOW_ONCE", "")
busy_until = os.environ.get("TEST_RUNNER_BUSY_UNTIL", "")
if os.environ.get("TEST_FREE_NOW_FREE") == "1":
    free = True
elif once:
    if Path(once).exists():
        Path(once).unlink()
        (root / "free-now-left").write_text("left\n")
        free = True
    else:
        if (root / "free-now-left").exists():
            (root / "free-now-after-leave").write_text("asked\n")
        free = False
else:
    free = not busy_until or Path(busy_until).exists()
print("free" if free else "busy")
raise SystemExit(0 if free else 1)
'''


RECORD_WRAPPER = r'''
import importlib.util
import json
import os
from pathlib import Path
import sys
from types import ModuleType

REAL_RECORDS: dict[Path, ModuleType] = {}


def real_record() -> object:
    path = Path(os.environ["TEST_REAL_RECORD"])
    if path not in REAL_RECORDS:
        with open(path.resolve().parents[2] / "scripts/lib/package_root.py") as package_root: exec(package_root.read(), {"__file__": package_root.name})
        specification = importlib.util.spec_from_file_location("fixture_record", path)
        assert specification is not None and specification.loader is not None
        module = importlib.util.module_from_spec(specification)
        sys.modules[specification.name] = module
        specification.loader.exec_module(module)
        _ = sys.modules.setdefault("scripts.buildlog.record", module)
        REAL_RECORDS[path] = module
    return REAL_RECORDS[path].main(sys.argv[1:])


def main() -> object:
    if sys.argv[1:2] == ["call"]:
        event = {"target": os.environ.get("BUILDLOG_TARGET", ""),
                 "hold_wait_s": float(os.environ.get("BUILDLOG_HOLD_WAIT_S", "0")),
                 "mem_wait_s": os.environ.get("BUILDLOG_MEM_WAIT_S", "0"),
                 "copy": os.environ.get("BUILDLOG_MAC_COPY", ""),
                 "copy_s": os.environ.get("BUILDLOG_MAC_COPY_S", ""),
                 "copy_count": os.environ.get("BUILDLOG_MAC_COPY_COUNT", ""),
                 "copy_natedev_s": os.environ.get("BUILDLOG_MAC_COPY_NATEDEV_S", "")}
        with (Path(os.environ["TEST_RUNNER_STATE"]) / "routing-records.jsonl").open("a") as output:
            output.write(json.dumps(event) + "\n")
    return real_record()


if __name__ == "__main__":
    raise SystemExit(main())
'''


ROUTING_CLOCK_BASH = r'''
# Use fixture time only in the disposable verify copy.
# Export the probe for child wait helpers.
fixture_routing_clock() {
    local now
    read -r now < "$TEST_ROUTING_CLOCK" || [[ -n "$now" ]]
    printf '%s.000000\n' "$now"
}
fixture_routing_probe() {
    local now
    read -r now < "$TEST_ROUTING_CLOCK" || [[ -n "$now" ]]
    printf '%s\n' "$now" >> "$TEST_RUNNER_STATE/retry-probes"
    printf '%s000000\n' "$now"
}
export -f fixture_routing_clock fixture_routing_probe
'''


class VerifyMacOffloadFixture(unittest.TestCase):
    """Independent disposable tools and state for real verify.sh processes."""

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root: Path = Path()
        self.home: Path = Path()
        self.bin_directory: Path = Path()
        self.board: Path = Path()
        self.runner: Path = Path()
        self.runner_state: Path = Path()
        self.cargo_events_path: Path = Path()
        self.environment: dict[str, str] = {}
        self.verify_script: Path = VERIFY
        self.placement_policy: dict[str, str] = {}
        self.provider_observations: list[placement.HostEvidenceKey] = []

    fixture_root: ClassVar[Path]
    fixture_seed: ClassVar[Path]
    fixture_environment: ClassVar[dict[str, str]]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="verify-mac-")
        cls.addClassCleanup(temporary.cleanup)
        cls.fixture_root = Path(temporary.name) / "case"
        cls.fixture_seed = Path(temporary.name) / "seed"
        cls.fixture_root.mkdir()
        builder = cls()
        builder.root = cls.fixture_root
        builder.build_fixture()
        cls.fixture_environment = builder.environment.copy()
        _ = shutil.copytree(cls.fixture_root, cls.fixture_seed, symlinks=True)
        shutil.rmtree(cls.fixture_root)

    @override
    def setUp(self) -> None:
        from scripts.build_hold import build_hold
        from scripts.build_queue import admission_protocol as wire, admission_service as service, placement
        from scripts.build_queue.admission_test_support import (
            caller_admission, caller_provider_controls, private_provider_evidence,
        )
        from scripts.mac_test import claim_state

        self.provider_observations = []
        if "fixture_seed" in type(self).__dict__:
            self.root = self.fixture_root
            self.addCleanup(shutil.rmtree, self.root)
            self.addCleanup(self.remove_build_root)
            _ = shutil.copytree(self.fixture_seed, self.root, symlinks=True)
            self.fixture_paths()
            self.environment = self.fixture_environment.copy()
            self.environment["TEST_ROOT_COMMIT"] = token_hex(20)
            # The class owns the bytecode cache. Each test restores source at the same path and mtime.
            self.environment["PYTHONPYCACHEPREFIX"] = str(self.root.parent / "bytecode")
            _ = self.environment.pop("PYTHONDONTWRITEBYTECODE", None)
        else:
            # Standalone consumers own their fixture through doCleanups().
            # The case folder keeps its sibling build root inside the private folder, as the class fixture does.
            self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "case"
            self.root.mkdir()
            self.build_fixture()
        self.addCleanup(self.assert_nothing_outlives)
        fake_mac_berth_install(self)
        admission = caller_admission(self, self.root, self.environment)
        # A loaded gate host can hold one queue answer past the live 0.5 s; a slow answer is not this fixture's subject (List 2628).
        admission.configure(waiting_pass_seconds=0.25, query_timeout_seconds=5)

        def provider(key: placement.HostEvidenceKey) -> placement.HostEvidence:
            self.provider_observations.append(key)
            with (self.runner_state / "provider-observations").open("a") as output:
                _ = output.write(key.destination.target + "\n")
            destination = key.destination
            eligibility: placement.HostEligibility = placement.AllowedHost()
            if destination.provider == "local":
                from scripts.build_targets import build_targets

                directory = Path(self.environment["BUILD_HOLD_DIR"])
                owner = key.local_hold_owner
                lineage = (build_targets.read_caller_lineage(admission.proc.path, owner.pid, owner.start_time)
                           if isinstance(owner, placement.SubmittingOwner)
                           else build_targets.UnavailableCallerLineage("the local caller identity is unavailable"))
                blocking = build_targets.hold_waited_on(build_hold.home_holds(directory), key.session, directory, lineage)
                if not isinstance(blocking, build_targets.NoBlockingHold):
                    eligibility = placement.TemporaryExclusion("blocked")
            else:
                provider_directory = (Path(self.environment["MAC_TEST_STATE_DIR"]) if destination.target == "mac" else
                                      self.home / ".local/state/build-targets" / destination.target)
                available = self.runner_state / "available-gib"
                until = self.placement_policy.get("TEST_RUNNER_BUSY_UNTIL", "")
                allow_runner_refusal = self.placement_policy.get("TEST_PROVIDER_ALLOW_RUNNER_REFUSALS") == "1"
                refusal = self.runner_state / "placement-refusal.json"
                outcome = self.runner_state / f"provider-outcome-{destination.target}.json"
                if outcome.exists():
                    refusal = outcome
                if self.placement_policy.get("TEST_PROVIDER_ROUTE_POLL_GATES") == "1" and refusal.exists():
                    from scripts.build_targets import build_targets

                    recorded = cast(dict[str, object], json.loads(refusal.read_text()))
                    attempt = cast(int, recorded["attempt"])
                    gate = (f"continue-sleep-{attempt}" if self.placement_policy.get("TEST_STEP_ROUTING_SLEEP") == "1"
                            else "continue-sleep")
                    # A test that releases the hold removes it before it writes the gate.
                    gate_open = (self.runner_state / gate).exists()
                    directory = Path(self.environment["BUILD_HOLD_DIR"])
                    request = admission.server.host_requests[key]
                    lineage = build_targets.read_caller_lineage(admission.proc.path, request.owner.pid, request.owner.start_time)
                    holding = build_targets.hold_waited_on(build_hold.home_holds(directory), key.session, directory, lineage)
                    allow_runner_refusal = (gate_open
                        and not isinstance(holding, build_targets.NoBlockingHold)
                        and self.placement_policy.get("TEST_RUNNER_BUSY_REASON") != "blocked")
                if self.placement_policy.get("TEST_FREE_NOW_ONCE"):
                    allow_runner_refusal = len(self.runner_events()) < 2
                if refusal.exists() and not allow_runner_refusal:
                    recorded = cast(dict[str, object], json.loads(refusal.read_text()))
                    if (recorded.get("target", "mac") == destination.target
                            and (not until or recorded["reason"] != "busy")):
                        eligibility = placement.TemporaryExclusion(cast(str, recorded["reason"]))
                configured = dict(line.split("=", 1) for line in (self.root / "build_targets.conf").read_text().splitlines()
                                  if "=" in line and not line.lstrip().startswith("#"))
                settings = self.root / configured.get("settings." + destination.target, "mac_test.conf")
                values = dict(line.split("=", 1) for line in settings.read_text().splitlines()
                              if "=" in line and not line.lstrip().startswith("#"))
                if configured.get("enabled." + destination.target) == "off":
                    eligibility = placement.TemporaryExclusion("off")
                elif ((backoff := provider_directory / "unreachable_until").exists()
                      and float(backoff.read_text()) > time.time()):
                    eligibility = placement.TemporaryExclusion("backoff")
                elif available.exists() and float(available.read_text()) == 0:
                    eligibility = placement.TemporaryExclusion("disk")
                elif (until and not Path(until).exists()
                      and not allow_runner_refusal):
                    reason_file = self.runner_state / "busy-reason"
                    reason = (reason_file.read_text().strip() if reason_file.exists()
                              else self.placement_policy.get("TEST_RUNNER_BUSY_REASON", "busy"))
                    eligibility = placement.TemporaryExclusion(reason)
                elif not self.ssh_probe_reaches(values.get("host", destination.host)):
                    eligibility = placement.TemporaryExclusion("unreachable")
            directory = (Path(self.environment["MAC_TEST_STATE_DIR"]) if destination.target == "mac" else
                         self.home / ".local/state/build-targets" / destination.target)
            controller = directory / "controller.json"
            if destination.provider == "ssh" and controller.exists():
                control = cast(dict[str, object], json.loads(controller.read_text()))
                if control.get("state") in ("stopped", "starting", "pending", "stopping"):
                    eligibility = placement.TemporaryExclusion("starting")
            paths = claim_state.StatePaths(directory, destination.target,
                platform="macos" if destination.provider == "mac" else "linux")
            return private_provider_evidence(admission, key, paths, eligibility)

        admission.server.host_probe = provider
        _ = caller_provider_controls(self, admission)
        start_berth_install_on_fake_mac_answer(admission.server)
        handle_request = admission.server.handle_request

        def refresh_after_release(request: wire.Request,
                                  connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                                  ) -> list[wire.Reply]:
            replies = handle_request(request, connection)
            if (isinstance(request, wire.ExecutionReport)
                    and request.assignment.destination.provider == "mac"
                    and isinstance(request.claim, placement.ProviderClaimReference)
                    and (request.claim.episode, request.claim.attempt) == (request.assignment.episode, request.assignment.attempt)
                    and isinstance(request.path, placement.DispatchPathSettled)
                    and isinstance(request.outcome, (placement.PrelaunchRefused, placement.AttemptDeclined))):
                assignment = request.assignment
                key = admission.server.placement_host_keys.get((assignment.episode, assignment.destination))
                reader = admission.server.host_readers.get(key) if key is not None else None
                if reader is not None:
                    drop_released_mac_claim(reader, request.claim)
            return replies

        admission.server.handle_request = refresh_after_release

    def ssh_probe_reaches(self, host: str) -> bool:
        ssh = self.bin_directory / "ssh"
        try:
            if ssh.read_bytes() == _REACHABLE_SSH_STUB and os.access(ssh, os.X_OK):
                return True
        except OSError:
            pass
        try:
            probe = subprocess.run([str(ssh), host, "true"], env=self.environment,
                                   stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return probe.returncode == 0

    def fixture_paths(self) -> None:
        self.home = self.root / "home"
        self.verify_script = self.home / ".claude/scripts/direct/verify.sh"
        self.bin_directory = self.root / "bin"
        self.board = self.root / "board"
        self.runner_state = self.root / "runner-state"
        self.cargo_events_path = self.root / "cargo-events.jsonl"
        self.runner = self.root / "runner.py"

    @property
    def build_root(self) -> Path:
        return self.root.with_name(f"{self.root.name}-build")

    def remove_build_root(self) -> None:
        if self.build_root.is_dir():
            shutil.rmtree(self.build_root)

    def build_fixture(self) -> None:
        from scripts.copies.copies_test_support import copies_environment
        from scripts.lib.helper_tree_test_support import VERIFY_HELPERS, copy_helpers, verify_test_environment
        from scripts.lint.memory_test_support import (UNREACHABLE_WAIT_FIXTURE, config_environment, copy_config_fixture,
                                                      write_config_fixture, write_pressure_reading)

        self.fixture_paths()
        self.addCleanup(self.remove_build_root)
        self.home.mkdir()
        claude = self.home / ".claude"
        scripts = claude / "scripts"
        scripts.mkdir(parents=True)
        _ = copy_helpers(self.home, *VERIFY_HELPERS)
        _ = copy_config_fixture(VERIFY.parent.parent.parent / "config", claude / "config")
        log = scripts / "buildlog"
        # Keep the recorder's import interface while the command records fixture observations.
        record_source = (VERIFY.parent.parent / "buildlog/record.py").read_text()
        record_library = record_source.partition('\nif __name__ == "__main__":')[0]
        self.write_executable(log / "record.py", record_library + RECORD_WRAPPER)
        self.bin_directory.mkdir()
        self.runner_state.mkdir()
        self.write_executable(self.bin_directory / "cargo", CARGO_STUB)
        self.write_executable(self.bin_directory / "git", GIT_STUB)
        self.write_executable(self.bin_directory / "rustc", RUSTC_STUB)
        self.write_executable(self.bin_directory / "taplo", "import sys\nif sys.argv[1:] == ['--version']:\n    print('taplo fixture 1.0')\n")
        self.write_executable(self.runner, RUNNER_STUB)
        self.write_executable(self.root / "free-now.py", FREE_NOW_STUB)
        blocker = "#!/bin/sh\nexit 99\n"
        for name in ("ssh", "rsync", "scp", "gh", "systemd-run"):
            self.write_executable(self.bin_directory / name, blocker)
        write_unconfigured_berth(self.bin_directory)
        self.write_executable(self.bin_directory / "ssh", _REACHABLE_SSH_STUB.decode("utf-8"))
        self.write_executable(self.bin_directory / "fixed-folder-holder", FIXED_FOLDER_HOLDER)
        reader = self.root / "lint-config.sh"
        _ = reader.write_text(
            "lint_config_enabled() { return 1; }\n"
            + "lint_config_skip_notice() { :; }\n",
            encoding="utf-8",
        )
        for name in (
            "tmp",
            "runtime",
            "state",
            "cache",
            "target",
            "cgroup",
            "cargo-home",
            ".git",
        ):
            (self.root / name).mkdir()
        _ = (self.root / "Cargo.toml").write_text(
            '[package]\nname = "sample"\nversion = "0.1.0"\nedition = "2021"\n',
            encoding="utf-8",
        )
        source = self.root / "src" / "lib.rs"
        source.parent.mkdir()
        _ = source.write_text("pub fn value() -> u8 { 1 }\n", encoding="utf-8")
        meminfo = self.root / "meminfo"
        _ = meminfo.write_text("MemAvailable: 67108864 kB\n", encoding="utf-8")
        # Admission must use this test's memory state, including pressure.
        pressure = self.root / "memory-pressure"
        write_pressure_reading(pressure)
        _ = write_config_fixture(self.root / "lint.conf")
        _ = write_config_fixture(self.root / "mac_test.conf")
        settings = self.root / "mac settings.conf"
        _ = write_config_fixture(settings, f"linux_only.{self.root.name}=\n", template="mac_test")
        config = self.root / "build_targets.conf"
        _ = write_config_fixture(config, "targets=mac,natedev\nkind.mac=ssh\nplatform.mac=macos\n"
            + f"settings.mac={settings.name}\nkind.natedev=local\nplatform.natedev=linux\n"
            + f"lanes.mac.{self.root.name.lower()}=1\nlanes.natedev.{self.root.name.lower()}=99\n"
            + UNREACHABLE_WAIT_FIXTURE)
        metadata: CargoMetadata = {
            "workspace_root": str(self.root),
            "workspace_members": ["sample-id"],
            "packages": [
                {
                    "name": "sample",
                    "id": "sample-id",
                    "features": {"default": [], "extra": []},
                    "manifest_path": str(self.root / "Cargo.toml"),
                    "dependencies": [],
                    "targets": [
                        {
                            "name": "sample",
                            "kind": ["lib"],
                            "test": True,
                            "src_path": str(source),
                        }
                    ],
                }
            ],
        }
        self.environment = {
            **verify_test_environment(),
            **config_environment(self.root),
            "HOME": str(self.home),
            "PATH": stub_build_tool_path(self.bin_directory),
            "RUSTUP_HOME": str(self.root / "rustup"),
            # The private toolchain is complete; host Nix discovery is unrelated.
            "IN_NIX_SHELL": "pure",
            "PACKAGE_ROOT": str(self.root),
            "CARGO_TARGET_DIR": str(self.root / "target"),
            "CARGO_HOME": str(self.root / "cargo-home"),
            # No jobserver pool: a test step takes no live /dev/steve token.
            "CARGO_MAKEFLAGS": f"--jobserver-auth=fifo:{self.root / 'no-pool'}",
            "TMPDIR": str(self.root / "tmp"),
            "XDG_RUNTIME_DIR": str(self.root / "runtime"),
            "XDG_STATE_HOME": str(self.root / "state"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "VERIFY_STEPS_DIR": str(self.root / "verify-steps"),
            "BUILDLOG_DIR": str(self.root / "buildlog"),
            "BUILDLOG_BUILDS_CGROUP": str(self.root / "cgroup"),
            "BUILDLOG_CI_CGROUP": str(self.root / "cgroup"),
            "BUILDLOG_ZRAM": str(self.root / "zram"),
            "BUILDLOG_MEMINFO": str(meminfo),
            "BUILDLOG_MEMORY_PRESSURE": str(pressure),
            "BUILDLOG_OFF": "1",
            "BUILDLOG_SCOPE": "0",
            "BUILD_HOLD_DIR": str(self.root / "build-hold"),
            "BUILD_HOLD_RELEASE_DIR": str(self.root / "release"),
            "STAFF_FILE": str(self.root / "staff.json"),
            "BUILDLOG_CALL_ID": "", "BUILDLOG_CALLER": "",
            "BUILD_TARGETS_SCRIPT": str(VERIFY.parent.parent / "build_targets" / "build_targets.py"),
            "BUILDLOG_HOLD_WAIT_FILE": "", "BUILDLOG_HOLD_WAITER_FILE": "",
            "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"),
            "MAC_TEST_STATE_DIR": str(self.root / "mac-state"),
            "MAC_IDLE_STATE_DIR": str(self.root / "mac-idle"),

            "MAC_TEST_CONFIG": str(settings),
            "CLAUDE_CODE_SESSION_ID": "", "BUILD_TARGETS_NOW": "",
            "BUILD_TARGETS_POLL_S": "0.25",
            "LINT_CONFIG_READER": str(reader),
            # A lint step would start the real floor sweep over host folders such as /tmp; no test here checks it.
            "LINT_SKIP_SWEEP": "1",
            "CONF_DIR": str(reader.parent),
            "UNIT_RUN_DIR": str(self.board),
            "UNIT_TEAM_ROLE": "test",
            "VERIFY_MAC_RUNNER": str(self.runner),
            "VERIFY_MAC_COPY_WATCH": str(VERIFY.parent.parent / "mac_test" / "copy_watch.py"),
            "VERIFY_MAC_TEST_SCRIPT": str(self.root / "free-now.py"),
            "TEST_RUNNER_STATE": str(self.runner_state),
            "TEST_REAL_PYTHON": sys.executable,
            "TEST_ROUTING_SLEEP_SCRIPT": str(self.bin_directory / "sleep"),
            "TEST_WAIT_HELPER": str(VERIFY.with_name("wait_for_test_state.py")),
            "TEST_CARGO_EVENTS": str(self.cargo_events_path),
            "TEST_TOKEN_RECORD": str(self.board / "locks" / "cargo.d" / "holder_pid"),
            "TEST_METADATA": json.dumps(metadata),
            "TEST_ROOT_COMMIT": token_hex(20),
            "TEST_RUNNER_SECONDS": "3.25",
            "TEST_REAL_RECORD": str(VERIFY.parent.parent / "buildlog" / "record.py"),
        }

        private = copies_environment(self.root)
        configuration = Path(self.environment["CONF_DIR"])
        settings_source = Path(private["CONF_DIR"]) / "build_folders.conf"
        _ = shutil.copy2(settings_source.with_name("copies.conf"), configuration / "copies.conf")
        settings_lines: list[str] = []
        for line in settings_source.read_text(encoding="utf-8").splitlines():
            key = line.partition("=")[0].strip()
            if key == "patterns.tool" or key.startswith("patterns.tool."):
                continue
            if key == "roots.build" or key.startswith("roots.build."):
                line = f"{key}={self.build_root}"
            settings_lines.append(line)
        settings_lines.append("patterns.tool={purpose}{suffix}")
        _ = (configuration / settings_source.name).write_text("\n".join(settings_lines) + "\n", encoding="utf-8")
        self.environment.update({key: value for key, value in private.items() if key not in ("HOME", "CONF_DIR")})
        seed_interpreter_cache(self.root / "cache")

    def write_executable(self, path: Path, source: str) -> None:
        from scripts.lib.checkout_test_support import write_python_tool

        # Private tools may start as links; replacing one must never edit its target.
        if path.is_symlink():
            path.unlink()
        if source.startswith("#!") and "python" not in source.splitlines()[0]:
            _ = path.write_text(source, encoding="utf-8")
            path.chmod(0o755)
        else:
            write_python_tool(path, source)

    def assigned_remote(self, target: str, verb: str, kind: str = "test") -> Path:
        """Request a real assignment for a private runner boundary."""
        from scripts.build_queue import admission_client, admission_protocol
        from scripts.mac_test import eligibility, offload

        path = self.runner_state / f"direct-{target}-{verb}.assignment"
        settings = self.root / ("linux.conf" if target == "peer" else "mac settings.conf")
        with mock.patch.dict(os.environ, self.environment, clear=True):
            args = offload.parser().parse_args(["run", "--repo-root", str(self.root),
                "--package", "sample", "--settings", str(settings),
                "--verb", verb, "--kind", kind, "--call-id", f"fixture-{os.getpid()}-{target}-{verb}",
                "--result", str(path.with_suffix(".result"))],
                namespace=offload.CliArguments())
            # No caller word names a machine (L2602 part a); the fixture sets the machine of its assignment.
            args.target = "" if target == "mac" else target
            request = offload.submit_direct_placement(offload.request_from_arguments(args), time.time(),
                                                       eligibility.read_config(settings))
            assert isinstance(request.placement, offload.AssignedOffloadRequest)
            admission_client.write_assignment(path, admission_protocol.Assignment(request.placement.assignment))
        return path

    def call_mac_functions(self, body: str, *, extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        """Call the real result and retry functions with private tools and records."""
        return self.finish_verify(self.start_mac_functions(body, extra=extra))

    def start_mac_functions(self, body: str, *, extra: dict[str, str] | None = None) -> ManagedProcess[str]:
        """Start the real result and retry functions with private tools and records."""
        install_fixed_cargo(self.bin_directory / "cargo")
        direct = self.root / "direct-functions"
        direct.mkdir(exist_ok=True)
        library = self.root / "lib"
        if not library.is_symlink():
            library.symlink_to(VERIFY.parent.parent / "lib", target_is_directory=True)
        functions = shell_functions(VERIFY,
            "collect_child", "remove_tool_folder", "verify_helper", "exec_verify_live_python",
            "first_free_fd", "finish_hana_gpu_cost",
            "try_mac_test", "find_mac_runner_pid", "forward_mac_runner_signal", "target_for_settings", "target_platform",
            "release_token", "stop_token_renewer",
            "step_state", "publish_step_state", "lint_code_files", "tree_key", "set_verdict_keys", "after_tree_change",
            "start_tree_watch", "finish_tree_watch", "stop_tree_watch", "remove_tree_watch", "cancel_tree_run",
            "record_remote_pass", "cache_record", "cache_lookup", "user_clock", "finish_mac_pass", "note_event",
            "collect_hold_wait", "collect_routing_wait", "phase_wait_start", "phase_wait_holder_flags", "phase_wait_finish", "phase_wait_finish_all",
            "finish_hold_wait", "release_wait_claim", "step_can_retry", "remote_step_kind",
            "placement_once", "placement_failed", "start_routing_wait", "wait_for_placement", "buildlog_memory_event",
            "announce_routing_hold_wait",
            "placement_wait_stamp", "placement_wait_clock", "wait_placement_step", "placement_wait_sleep",
            "route_compiling_step", "sync_token_state",
            "pinned_target_refuse", "record_token_wait", "renew_token", "wait_for_token_renewal", "start_token_renewer",
            "try_reserved_target", "mac_only_refuse",
            "route_test", "check_routing_hold")
        functions += shell_functions(VERIFY.parent.parent / "lint/invoke.sh", "buildlog_now")
        functions += shell_functions(VERIFY.parent.parent / "lint/memory_gate.sh",
                                     "build_hold_nothing_held", "build_hold_check_result",
                                     "build_check_stop", "build_check_record_failure")
        script = direct / "verify.sh"
        setup = r'''
set -euo pipefail
VERIFY_START_DIR=$TEST_REAL_DIRECT
PY=$TEST_REAL_DIRECT/../lib/py
VERIFY_START_DIR=$TEST_REAL_DIRECT
CMD=test PKG=sample ARGS=(sample) NEXTEST_ARGS=(-p sample --no-tests=warn)
FILTER_RUN=${TEST_DIRECT_FILTER:-0}
if [[ "$FILTER_RUN" == 1 ]]; then ARGS+=(--filter alpha); NEXTEST_ARGS+=(--filter-expr 'test(alpha)'); fi
TREE_WATCH_SCRIPT=$TEST_REAL_DIRECT/tree_watch.py
BUILD_FOLDERS_SCRIPT=$TEST_REAL_DIRECT/../lib/build_folders.py
BUILDLOG_RECORD=$HOME/.claude/scripts/buildlog/record.py
BUILDLOG_CALL_ID=direct-$$
export BUILDLOG_CALL_ID BUILDLOG_CALLER=verify
HOLD_WAIT_DIR=$TEST_RUNNER_STATE/hold
mkdir -p "$HOLD_WAIT_DIR"
GATE_METADATA_FILE="$HOLD_WAIT_DIR/cargo-metadata"
printf '%s\n' "$TEST_METADATA" > "$GATE_METADATA_FILE"
: > "$HOLD_WAIT_DIR/remote-step-kinds"
BUILDLOG_HOLD_WAIT_FILE=$HOLD_WAIT_DIR/seconds
ROUTING_WAIT_STARTED="" PHASE_WAIT_SESSION="" PHASE_RESOURCE_WAIT=""
PHASE_TOKEN_OBSERVATION="" PHASE_TOKEN_HOLDER=""
PLACEMENT_WAIT_MEMORY=0 PLACEMENT_RETRY_NOTICE_SHOWN=0
CACHE_DIR=$UNIT_RUN_DIR/verify_cache
MAC_RUNNER=$VERIFY_MAC_RUNNER MAC_TEST_SCRIPT=$VERIFY_MAC_TEST_SCRIPT
BUILDLOG_MAC_IDLE_HOOK=""
MAC_LEAVE_SETTINGS=$MAC_TEST_CONFIG MAC_LEAVE_REASON=""
MAC_RETRY_AFTER=0 MAC_RETRY_NOTICE_SHOWN=0
SSH_RETIRED_SETTINGS=() SSH_RETRY_SETTINGS=() SSH_RETRY_DEADLINES=()
SSH_RETRY_AFTER_SETTINGS="" SSH_RESERVE_RECOVERY=""
SSH_RETRYABLE_REASON='^(busy|blocked|disk|backoff|unreachable|state|copy|mac_busy)$'
MAC_VERB=nextest MAC_SOURCE_ROOT="" MAC_VERB_ARGS=() MAC_FINISH_CALL=1 MAC_PASSED=0
MAC_ENV_NAMES=() VERIFY_MAC_ENVIRONMENT=() MAC_FETCH_GIVEN=0
MAC_RESULT_FILE="" MAC_LOG_FILE="" MAC_RUNNER_PID="" MAC_ONLY=0 LOCAL_ONLY=0
MAC_RUNNER_LAUNCHING=0 MAC_RUNNER_PRIOR_JOB=""
PINNED_TARGET="" STEP_FORCE_MAC=0
PLACEMENT_STEP_NUMBER=0 PLACEMENT_EPISODE="" PLACEMENT_ATTEMPT="" PLACEMENT_COMMAND=()
PLACEMENT_ASSIGNMENT_FILE="" PLACEMENT_GRANT_FILE="" PLACEMENT_PROVIDER=""
PLACEMENT_SINCE="" PLACEMENT_SOURCE_KEY="" PLACEMENT_SESSION=""
admit_verify_run() { :; }
LOCAL_RELEASE_WAIT_SCRIPT=${VERIFY_LOCAL_RELEASE_WAIT_SCRIPT:-$HOME/.claude/scripts/direct/local_release_wait.py}
STEP_RECORD_ACTIVE=0 STEP_WRITES_TREE=0 STEP_RUNS_ON=any_target
STEP_TARGET_TABLE=$(printf 'mac\teligible\t-\t%s\tmacos' "$MAC_TEST_CONFIG")
TREE_WATCH_PID="" TREE_WATCH_DIR="" RUN_STEP_PID="" RUN_LOG=""
VERDICT_KEY="" VERDICT_TREE_KEY="" CALL_NOTED=0
BUILDLOG_MAC="" BUILDLOG_MAC_REASON="" BUILDLOG_MAC_HOLDER="" BUILDLOG_MAC_S=""
BUILDLOG_MAC_COPY="" BUILDLOG_MAC_COPY_S="" BUILDLOG_MAC_COPY_COUNT="" BUILDLOG_MAC_COPY_NATEDEV_S=""
DOC_REPO_TOP=$PACKAGE_ROOT
BOARD_HELPER=$TEST_REAL_DIRECT/board.sh BOARD_DIR=$UNIT_RUN_DIR BOARD_SLOT=direct
TOKEN_USED=0 TOKEN_HELD=0 TOKEN_RENEWER_PID="" TOKEN_WAITED=0
VERIFY_MONOTONIC_OFFSET_US=0
trap 'finish_tree_watch; finish_hold_wait; release_token' EXIT
'''
        invoke = 'source "$TEST_REAL_DIRECT/../lint/invoke.sh"\n'
        _ = script.write_text(invoke + functions + setup + '\neval "$1"\n', encoding="utf-8")
        return self.enterContext(launch_process(["bash", str(script), body], cwd=self.root,
                                   env={**self.environment, "TEST_REAL_DIRECT": str(VERIFY.parent),
                                        "TEST_TOKEN_RECORD": str(self.board / "locks/cargo.d/holder_pid"),
                                        **(extra or {})},
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))

    def verify(
        self, *arguments: str, extra: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.finish_verify(self.start_verify(*arguments, extra=extra))

    def finish_verify(self, process: subprocess.Popen[str] | ManagedProcess[str]) -> subprocess.CompletedProcess[str]:
        """Stop owned processes before an exceptional exit reaches the next case."""
        try:
            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
            return subprocess.CompletedProcess(process.args, process.wait(timeout=TEST_HANG_GUARD_SECS), output, errors)
        except BaseException:
            try:
                self.capture_queue_state()
            finally:
                self.stop_verify(process)
            raise

    def capture_queue_state(self) -> None:
        """Keep the private queue state before process cleanup changes it."""
        from scripts.build_queue.admission_test_support import caller_admission

        admission = caller_admission(self, self.root, self.environment)
        with admission.loop_turn():
            state = dict(requests=admission.server.placement_requests,
                         assignments=admission.server.assignments,
                         current=admission.server.current_assignments)
            _ = (self.runner_state / "failed-queue-state.txt").write_text(repr(state))

    def start_verify(
        self, *arguments: str, extra: dict[str, str] | None = None
    ) -> ManagedProcess[str]:
        arguments, pin = machine_pin(arguments)
        extra = {**pin, **(extra or {})}
        command = self.prepare_verify(*arguments, extra=extra)
        environment = {**self.environment, **extra}
        # Mark the verify workload and its descendants.
        runner_state = environment.pop("TEST_RUNNER_STATE")
        return self.enterContext(launch_process(
            ["env", f"TEST_RUNNER_STATE={runner_state}", *command],
            cwd=self.root,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ))

    def prepare_verify(self, *arguments: str, extra: dict[str, str] | None = None) -> list[str]:
        self.placement_policy = {**self.environment, **(extra or {})}
        install_fixed_cargo(self.bin_directory / "cargo")
        return ["bash", str(self.verify_script), *arguments]

    def cargo_events(self) -> list[CargoEvent]:
        if not self.cargo_events_path.exists():
            return []
        return [
            cast(CargoEvent, json.loads(line))
            for line in self.cargo_events_path.read_text(encoding="utf-8").splitlines()
        ]

    def runner_events(self) -> list[RunnerEvent]:
        path = self.runner_state / "runner-events.jsonl"
        if not path.exists():
            return []
        return [
            cast(RunnerEvent, json.loads(line))
            for line in path.read_text(encoding="utf-8").splitlines()
        ]

    def local_runs(self) -> list[CargoEvent]:
        return [
            event
            for event in self.cargo_events()
            if event["args"][:2] == ["nextest", "run"]
        ]

    def call_records(self) -> list[CallRecord]:
        return [
            cast(CallRecord, json.loads(line))
            for path in (self.root / "buildlog").glob("*/*.jsonl")
            for line in path.read_text(encoding="utf-8").splitlines()
            if cast(dict[str, object], json.loads(line)).get("kind") == "call"
        ]

    def last_call(self) -> CallRecord:
        records = self.call_records()
        self.assertTrue(records)
        return records[-1]

    def saved_results(self) -> list[Path]:
        cache = self.board / "verify_cache"
        return list(cache.glob("*.pass")) + list(cache.glob("*.fail"))

    def clear_observations(self) -> None:
        self.cargo_events_path.unlink(missing_ok=True)
        for outcome in self.runner_state.glob("provider-outcome-*.json"):
            outcome.unlink()
        for name in ("runner-events.jsonl", "runner-started", "runner-signal", "runner-signals-ready", "placement-refusal.json"):
            (self.runner_state / name).unlink(missing_ok=True)

    def wait_for_path(self, path: Path,
                      processes: Sequence[subprocess.Popen[str] | ManagedProcess[str]] = ()) -> None:
        self.wait_until(path.exists, str(path), processes)

    def route_waits_through_sleep(self, script: str = SLEEP_STUB) -> None:
        """Send placement waits through the sleep stand-in, so a test can pause or count them."""
        self.write_executable(self.bin_directory / "sleep", script)
        routing_wait = self.root / "routing-wait.py"
        self.write_executable(routing_wait, ROUTING_WAIT_STUB)
        self.environment["VERIFY_LOCAL_RELEASE_WAIT_SCRIPT"] = str(routing_wait)

    def routing_fixture(self) -> Path:
        from scripts.build_hold import build_hold

        wrapper = self.root / "targets-wrapper.py"
        self.write_executable(wrapper, TARGETS_WRAPPER)
        self.route_waits_through_sleep()
        self.environment.update({"BUILD_TARGETS_SCRIPT": str(wrapper),
                                 "TEST_REAL_TARGETS": str(VERIFY.parent.parent / "build_targets" / "build_targets.py")})
        with self.hold_environment():
            holders = Path(self.environment["BUILD_HOLD_DIR"])
            _ = build_hold.start_hold(holders, build_hold.HolderIdentity("hana", "hana"), "render checks", build_hold.NoReleaseEta(), datetime.now().astimezone())
            cycle = build_hold.read_cycle()
            assert not isinstance(cycle, build_hold.NoCycle)
            return self.root / "release" / cycle["id"] / "cycle.json"

    def control_routing_clock(self) -> Path:
        clock = self.runner_state / "routing-clock"
        _ = clock.write_text("100")
        # Preserve relative helper paths. Replace only clock expressions.
        scripts = self.root / "clock-scripts"
        direct = scripts / "direct"
        direct.mkdir(parents=True)
        for sibling in VERIFY.parent.parent.iterdir():
            if sibling.name != "direct":
                selected = self.home / ".claude/scripts" / sibling.name if sibling.name == "buildlog" else sibling
                (scripts / sibling.name).symlink_to(selected, target_is_directory=selected.is_dir())
        for helper in VERIFY.parent.iterdir():
            if helper.name != "verify.sh":
                (direct / helper.name).symlink_to(helper, target_is_directory=helper.is_dir())
        source = VERIFY.read_text()
        source = source.replace("local now=$EPOCHREALTIME", "local now=$(fixture_routing_clock)")
        source = source.replace("ROUTING_WAIT_STARTED=$EPOCHREALTIME", "ROUTING_WAIT_STARTED=$(fixture_routing_clock)")
        source = source.replace("buildlog_now\n", "BUILDLOG_NOW=$(fixture_routing_clock)\n")
        source = source.replace("${EPOCHREALTIME/./}", "$(fixture_routing_probe)")
        # Fixture time uses monotonic seconds. Its offset is zero.
        source = source.replace(" - VERIFY_MONOTONIC_OFFSET_US", "")
        source = source.replace('"$VERIFY_MONOTONIC_OFFSET_US" "${deadline/./}"', '0 "${deadline/./}"')
        self.verify_script = direct / "verify.sh"
        _ = self.verify_script.write_text(source.replace("set -euo pipefail", ROUTING_CLOCK_BASH + "\nset -euo pipefail", 1))
        self.environment["TEST_ROUTING_CLOCK"] = str(clock)
        return clock

    @contextmanager
    def hold_environment(self, timeout: float = TEST_HANG_GUARD_SECS) -> Generator[None, None, None]:
        from scripts.build_hold import build_hold

        with mock.patch.dict(os.environ, {name: self.environment[name] for name in (
            "HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME",
            "BUILD_HOLD_DIR", "BUILD_HOLD_RELEASE_DIR",
            "BUILDLOG_DIR", "MAC_TEST_STATE_DIR", "NOTIFIER_SESSIONS_DIR")}), \
             mock.patch.dict(os.environ, {"UNIT_RUN_DIR": "", "UNIT_SESSION_DIR": "",
                                          "BUILDLOG_CALL_ID": "", "BUILDLOG_CALLER": ""}), \
             mock.patch.object(build_hold, "socket_for", return_value=build_hold.RecipientLive("/test/socket")), \
             mock.patch.object(build_hold, "send_release", return_value=build_hold.ReleaseDelivered()), \
             hold_recorder_exits(timeout):
            yield

    def release_local_hold(self) -> None:
        from scripts.build_hold import build_hold

        with self.hold_environment():
            _ = build_hold.release_cycle(Path(self.environment["BUILD_HOLD_DIR"]), "hana")

    def routing_events(self) -> list[RoutingEvent]:
        path = self.runner_state / "routing-events.jsonl"
        return [cast(RoutingEvent, json.loads(line)) for line in path.read_text().splitlines()] if path.exists() else []

    def routing_record(self) -> RoutingRecord:
        records = (self.runner_state / "routing-records.jsonl").read_text().splitlines()
        self.assertTrue(records)
        return cast(RoutingRecord, json.loads(records[-1]))

    def child_marker(self) -> str:
        """Return the environment entry that marks the verify workload."""
        return f"TEST_RUNNER_STATE={self.runner_state}"

    def stop_verify(self, process: subprocess.Popen[str] | ManagedProcess[str]) -> None:
        """Kill the call and every process under it, its steps' own groups and sessions too."""
        if isinstance(process, ManagedProcess):
            process.close()
            return
        _ = reap(self.child_marker())
        _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)

    def assert_nothing_outlives(self, *, guardian: int = 0) -> None:
        # Wait for detached lint recorders to exit.
        remaining = wait_for_marker_exit(self.child_marker(), TEST_HANG_GUARD_SECS, guardian=guardian)
        if remaining:
            survivors = reap(self.child_marker(), guardian=guardian)
            for pid in remaining:
                _ = survivors.setdefault(pid, "exited before reap")
            commands = "\n".join(f"{pid}: {command}" for pid, command in sorted(survivors.items()))
            self.fail(f"processes outlived the test:\n{commands}")

    def start_routing(self, reason: str = "busy", *, pause_retry: bool = False,
                      step_sleep: bool = False, once: Path | None = None,
                      arguments: tuple[str, ...] = (), holder: str = "other tests") -> ManagedProcess[str]:
        real_sleep = shutil.which("sleep")
        assert real_sleep is not None
        process = self.start_verify("test", "sample", "--filter", "alpha", "--no-cache", *arguments, extra={
            **({"TEST_FREE_NOW_ONCE": str(once)} if once else {}),
            "TEST_PROVIDER_ROUTE_POLL_GATES": "1", "TEST_REAL_SLEEP": real_sleep,
            "TEST_RUNNER_BUSY_UNTIL": str(self.runner_state / "mac-free"),
            "TEST_RUNNER_BUSY_REASON": reason, "TEST_RUNNER_HOLDER": holder, "TEST_PAUSE_ROUTING_SLEEP": "1",
            "TEST_PROVIDER_ALLOW_RUNNER_REFUSALS": "1", "TEST_ROUTE_SLEEP_AFTER_RUNNER": "1",
            "TEST_RUNNER_PAUSE_RETRY": "1" if pause_retry else "0",
            "TEST_STEP_ROUTING_SLEEP": "1" if step_sleep else "0",
            "TEST_RUNNER_MAC": "passed", "TEST_RUNNER_STATUS": "0",
        })
        self.addCleanup(self.stop_verify, process)
        self.wait_for_path(self.runner_state / "routing-sleep", (process,))
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(len(self.runner_events()), 1)
        self.assertIsNone(process.poll())
        return process

    def assert_no_pending_calls(self, cycle_path: Path) -> None:
        from scripts.build_hold import build_hold

        cycle = cast(build_hold.HoldCycle, json.loads(cycle_path.read_text()))
        self.assertEqual(cycle["entries"], [])

    def resume_routing_sleep(self, step: int) -> None:
        _ = (self.runner_state / f"continue-sleep-{step}").write_text("continue\n")
        self.wait_for_path(self.runner_state / f"routing-sleep-{step + 1}")

    def assert_natedev_cargo_stopped(self, cargo_fd: int) -> None:
        readable, _, _ = select.select([cargo_fd], [], [], TEST_HANG_GUARD_SECS)
        self.assertTrue(readable, "Cargo is still running after the Mac won")
        self.assertFalse((self.runner_state / "cargo-finished").exists())

    def wait_until(self, condition: Callable[[], bool], what: str,
                   processes: Sequence[subprocess.Popen[str] | ManagedProcess[str]] = (),
                   *, directory: Path | None = None) -> None:
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        descriptors: list[int] = []
        try:
            for process in processes:
                try:
                    descriptors.append(os.pidfd_open(process.pid))
                except ProcessLookupError:
                    pass
            with local_release_waiter(directory or self.root, self.root / "tmp",
                                      RELEASE_CHANGES | inotify.IN_MODIFY) as events:
                while True:
                    events.arm()
                    if condition():
                        return
                    for process in processes:
                        if process.poll() is not None:
                            # A process can exit after the first condition check.
                            if condition():
                                return
                            output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                            self.fail(f"verify exited {process.returncode} before {what}: {output + errors}")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self.fail(f"timed out waiting for {what}")
                    if isinstance(events, LocalReleaseEvents):
                        readable, _, _ = select.select([events.descriptor, *descriptors], [], [], remaining)
                        if events.descriptor in readable:
                            # Fixture markers are arbitrary names, including open logs;
                            # consume every directory event, not just hold-state names.
                            _ = os.read(events.descriptor, 65536)
                    else:
                        events.wait(min(0.01, remaining))
        finally:
            for descriptor in descriptors:
                os.close(descriptor)

    def wait_for_memory_wait(self, process: ManagedProcess[str]) -> None:
        """Wait for a held reply from this fixture's service."""
        self.wait_until(lambda: self.memory_wait_delivered(process.pid), "the delivered admission wait", (process,))

    def memory_wait_delivered(self, pid: int | None = None) -> bool:
        """True when a verify, or the verify of this process, saved a held reply."""
        from scripts.build_queue import admission_client, admission_protocol as wire

        for path in (wait for hold in tool_folders(self.root / "tmp", "verify", pid=pid)
                     for wait in hold.glob("placement-*.json.wait")):
            try:
                notice = wire.parse_record(path.read_text(), admission_client.PlacementWaitNotice)
            except (OSError, ValueError):
                continue
            if isinstance(notice.last_reply, wire.Wait):
                return True
        return False

    def keep_mac_busy_until_memory_wait(self) -> None:
        """Free the Mac in the first probe after a verify saved its memory wait. As in service, no ask frees it."""
        from scripts.build_queue import placement
        from scripts.build_queue.admission_test_support import caller_admission, caller_provider_controls

        controls = caller_provider_controls(self, caller_admission(self, self.root, self.environment))
        controls.set_host("mac", placement.TemporaryExclusion("busy"))
        reader = controls.reader

        def read(key: placement.HostEvidenceKey) -> placement.HostEvidence:
            if key.destination.target == "mac" and self.memory_wait_delivered():
                _ = controls.hosts.pop("mac", None)
            return reader(key)

        controls.reader = read

    def hold_memory(self) -> Path:
        """Hold admission through its private memory reading. Preserve unrelated sleep commands."""
        from scripts.build_queue.admission_test_support import caller_admission

        _ = caller_admission(self, self.root, self.environment).occupy_host()
        meminfo = Path(self.environment["BUILDLOG_MEMINFO"])
        _ = meminfo.write_text("MemAvailable: 0 kB\n", encoding="utf-8")
        return meminfo

    def leave_once(self) -> dict[str, str]:
        once = self.runner_state / "free-once"
        _ = once.write_text("free\n")
        return {"TEST_FREE_NOW_ONCE": str(once)}

    def free_now_settings(self) -> list[str]:
        settings = self.root / "build_targets.conf"
        values = dict(line.split("=", 1) for line in settings.read_text().splitlines() if "=" in line)
        return [str((settings.parent / values["settings." + key.destination.target]).resolve())
                for key in self.provider_observations if key.destination.provider != "local"]

    def free_now_roots(self) -> list[str]:
        return ["--repo-root " + key.repository for key in self.provider_observations
                if key.destination.provider != "local"]

    def set_mac_answer(self, mode: str, reason: str, status: int) -> None:
        answer = self.runner_state / "runner-answer"
        temporary = answer.with_suffix(".new")
        _ = temporary.write_text(f"{mode}\n{reason}\n{status}\n")
        _ = temporary.replace(answer)

    def set_verb_answer(self, verb: str, mode: str, status: int, fix: str = "") -> None:
        """Answer one Mac verb; fix is the fix= word of a mend-fix result."""
        _ = (self.runner_state / f"runner-answer-{verb}").write_text(f"{mode}\n\n{status}\n{fix}\n")

    def runner_episode(self) -> str:
        """Read the episode from the actual runner assignment."""
        from scripts.build_queue import admission_client

        words = self.runner_events()[-1]["args"]
        saved = admission_client.read_assignment(Path(words[words.index("--assignment-file") + 1]))
        return saved.assignment.episode

    def wait_for_retry_probe(self, clock: int, process: ManagedProcess[str]) -> None:
        """Advance the queue to the requested retry observation."""
        from scripts.build_queue import admission_client, admission_protocol as wire, placement
        from scripts.build_queue.admission_test_support import caller_admission, caller_provider_controls

        admission = caller_admission(self, self.root, self.environment)
        controls = caller_provider_controls(self, admission)
        self.wait_until(lambda: any(isinstance(saved.state, placement.ClosedAssignment)
                                  for saved in admission.server.assignments.values()),
                        "a settled remote attempt", (process,))
        def delivered_retry_wait() -> bool:
            for path in (queued for hold in tool_folders(self.root / "tmp", "verify", pid=process.pid)
                         for queued in hold.glob("placement-*.json.queued")):
                try:
                    queued = wire.parse_record(path.read_text(), admission_client.QueuedPlacementEpisode)
                except (OSError, ValueError):
                    continue
                if queued.episode == self.runner_episode():
                    return True
            return False

        self.wait_until(delivered_retry_wait, "the delivered retry wait", (process,))
        with admission.loop_turn():
            saved = [saved for saved in admission.server.assignments.values()
                     if isinstance(saved.state, placement.ClosedAssignment)][-1]
            assert isinstance(saved.retry, placement.RetryAt)
            event = self.runner_events()[-1]
            assert "clock" in event
            reported_clock = int(event["clock"])
            target = saved.retry.deadline - 180 + clock - reported_clock
            delta = max(0.0, target - admission.clock.now())
        controls.advance(delta)
        with admission.loop_turn():
            _ = admission.server.run_pass()

    def check_temporary_mac_decline(self, wait_kind: str, mode: str, reason: str,
                                    *, repeat_decline: bool = True) -> None:
        from scripts.build_hold import build_hold
        from scripts.build_queue import admission_protocol as wire, admission_service as service, placement
        from scripts.build_queue.admission_test_support import caller_admission

        clock = self.control_routing_clock()
        meminfo = Path(self.environment["BUILDLOG_MEMINFO"])
        admission = caller_admission(self, self.root, self.environment)
        if wait_kind == "routing":
            _ = self.routing_fixture()
        elif wait_kind == "first_hold":
            _ = self.routing_fixture()
            record = self.root / "hold-after-routing.json"
            _ = (Path(self.environment["BUILD_HOLD_DIR"]) / "hana").replace(record)
            previous = admission.server.handle_request
            published = False

            def hold_after_routing(request: wire.Request,
                                   connection: service.Connection | service.NoConnection = service.NO_CONNECTION) -> list[wire.Reply]:
                nonlocal published
                if isinstance(request, wire.ExecutionReport) and not published:
                    _ = shutil.copyfile(record, Path(self.environment["BUILD_HOLD_DIR"]) / "hana")
                    published = True
                return previous(request, connection)

            _ = self.enterContext(mock.patch.object(admission.server, "handle_request", side_effect=hold_after_routing))

        else:
            meminfo = self.hold_memory()
        notice = self.runner_state / "mac-retry-notice"
        reply_filter = admission.server.reply_filter

        def observe_retry(reply: wire.Reply) -> wire.Reply:
            if isinstance(reply, wire.PlacementWait) and any(item.target == "mac" for item in reply.retry_notices):
                notice.touch()
            return reply_filter(reply)

        admission.server.reply_filter = observe_retry
        self.set_mac_answer(mode, reason, 75)
        self.environment["TEST_FREE_NOW_FREE"] = "1"
        process = self.start_verify("test", "sample", "--no-cache")
        self.addCleanup(self.stop_verify, process)
        self.wait_for_path(notice, (process,))
        self.wait_for_retry_probe(100, process)
        self.assertEqual(len(self.runner_events()), 1)

        if wait_kind == "hold":
            wrapper = self.root / "targets-wrapper.py"
            self.write_executable(wrapper, TARGETS_WRAPPER)
            # The child already has this wrapper path from its environment.
            with self.hold_environment():
                _ = build_hold.start_hold(Path(self.environment["BUILD_HOLD_DIR"]),
                    build_hold.HolderIdentity("hana", "hana"), "render checks",
                    build_hold.NoReleaseEta(), datetime.now().astimezone())
            _ = meminfo.write_text("MemAvailable: 67108864 kB\n")
        episode = self.runner_episode()
        if wait_kind in ("hold", "first_hold"):
            self.wait_until(lambda: any(candidate.destination.provider == "local"
                    and isinstance(candidate.eligibility, placement.TemporaryExclusion)
                    and candidate.eligibility.reason == "blocked"
                    for candidate in admission.server.placement_eligibility.get(episode, ())),
                "the same episode blocked by the local hold", (process,))
            self.assertIn(episode, admission.server.placement_requests)
            self.assertNotIn(episode, admission.server.current_assignments)

        _ = clock.write_text("279")
        self.wait_for_retry_probe(279, process)
        self.assertEqual(len(self.runner_events()), 1)
        if not repeat_decline:
            self.set_mac_answer("passed", "", 0)
        _ = clock.write_text("280")
        self.wait_for_retry_probe(280, process)
        if repeat_decline:
            self.wait_until(lambda: len(self.runner_events()) == 2, "second Mac attempt", (process,))
            self.wait_until(lambda: sum(isinstance(saved.state, placement.ClosedAssignment)
                    for saved in admission.server.assignments.values()) >= 2,
                "the settled second attempt", (process,))
            _ = clock.write_text("459")
            self.wait_for_retry_probe(459, process)
            self.assertEqual(len(self.runner_events()), 2)
            self.set_mac_answer("passed", "", 0)
            _ = clock.write_text("460")
            self.wait_for_retry_probe(460, process)
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 0, output + errors)
        self.assertEqual(len(self.runner_events()), 3 if repeat_decline else 2)
        self.assertEqual(self.local_runs(), [])
        self.assertEqual(errors.count("waiting 180 s before each retry"), 1)
        self.assertEqual(self.last_call()["mac"], "passed_full")
        if wait_kind in ("hold", "first_hold"):
            authorized = [saved.assignment.episode for saved in admission.server.assignments.values()
                          if isinstance(saved.permission, placement.PermissionConsumed)]
            self.assertEqual(set(authorized), {episode})
        for event in self.runner_events()[1:]:
            self.assertNotIn("--last-decline", event["args"])

    def start_copy_call(self, *words: str, copy: dict[str, str]) -> tuple[ManagedProcess[str], int, int]:
        """Keep the Mac busy until Cargo publishes its start record.

        Return the Verify process, the Mac copy PID, and the Cargo pidfd.
        """
        from scripts.build_queue.admission_test_support import caller_admission
        from scripts.lib.process_group import open_descendant_pidfd
        from scripts.mac_test import claim_state

        admission = caller_admission(self, self.root, self.environment)
        identity = ["--claim-id", "fixture-busy-claim", "--episode", "fixture-busy-episode",
                    "--attempt", "fixture-busy-attempt"]
        with admission.loop_turn():
            busy = invoke_mac_claim(["claim", "--pid", str(os.getpid()), "--what", "other tests",
                                     "--worktree", str(self.root), *identity], self.environment, self.root)
        self.assertEqual(busy.returncode, 0, busy.stdout + busy.stderr)
        busy_released = False

        def release_busy() -> None:
            nonlocal busy_released
            if busy_released:
                return
            from scripts.mac_test import mac_test

            args = mac_test.CliArguments()
            args.pid, args.target = os.getpid(), "mac"
            args.claim_id, args.episode, args.attempt = "fixture-busy-claim", "fixture-busy-episode", "fixture-busy-attempt"
            with admission.loop_turn():
                status = mac_test.command_release(args, claim_state.StatePaths(Path(self.environment["MAC_TEST_STATE_DIR"])))
            self.assertEqual(status, 0)
            busy_released = True

        self.addCleanup(release_busy)
        process = self.start_verify("test", "sample", *words, "--no-cache", extra={
            **copy,
            "TEST_RUNNER_BUSY_UNTIL": str(self.runner_state / "mac-free"),
            "TEST_CARGO_HOLD": "1"})
        self.addCleanup(self.stop_verify, process)
        cargo_started = self.runner_state / "cargo-compiling"
        self.wait_until(cargo_started.is_file,
                        "the natedev Cargo start record", (process,), directory=self.runner_state)
        cargo_fd = open_descendant_pidfd(int(cargo_started.read_text(encoding="utf-8")))
        self.addCleanup(os.close, cargo_fd)
        release_busy()
        _ = (self.runner_state / "mac-free").write_text("free\n")
        copy_started = self.runner_state / "copy-started"
        self.wait_until(copy_started.is_file,
                        "the Mac copy start record", (process,), directory=self.runner_state)
        self.assertEqual(len(self.runner_events()), 0)
        return process, int(copy_started.read_text(encoding="utf-8")), cargo_fd

    def wait_for_reaped(self, pid: int, processes: Sequence[subprocess.Popen[str] | ManagedProcess[str]]) -> None:
        # Only the watcher collects its copy, and it reads the copy's result
        # when it does: a gone pid means the watcher has taken the result.
        # After collecting a yielded copy, the watcher publishes its next
        # candidate. Watch that directory so PID collection wakes the predicate.
        self.wait_until(lambda: not Path(f"/proc/{pid}").exists(), f"the copy {pid} to be collected", processes,
                        directory=Path(self.environment["MAC_TEST_STATE_DIR"]) / "copy_candidates")

    def assert_copy_record(self, outcome: str, target: str) -> None:
        record = self.routing_record()
        self.assertEqual((record["copy"], record["copy_count"], record["target"]), (outcome, "1", target))
        self.assertGreaterEqual(float(record["copy_s"]), 0)
        self.assertGreaterEqual(float(record["copy_natedev_s"]), 0)


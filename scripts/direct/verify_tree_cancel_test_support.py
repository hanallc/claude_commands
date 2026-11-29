"""Private workspace seeds and real process trees for verify cancellation tests."""
from __future__ import annotations

from scripts.lib.process_supervisor import ManagedProcess, launch as launch_process

from scripts.lib.helper_tree_test_support import verify_test_environment
from scripts.build_queue.admission_test_support import (
    AdmissionFixture, caller_admission, caller_provider_controls, private_provider_evidence,
)
from scripts.build_queue import placement
from scripts.mac_test import claim_state
from scripts.direct.verify_mac_offload_test_support import ASSIGNED_RUNNER_SETUP
from scripts.lint.memory_test_support import write_config_fixture

import json
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import cast, override

from scripts.agents.detached_runs import RunRecord
from scripts.direct.test_tree_watch import write_workspace
from scripts.direct.verify_lint_scope_test_support import CARGO_MEND_DISPATCH_SOURCE, write_fixture_cargo_mend
from scripts.direct.verify_token_ownership_test_support import VerifyTokenOwnershipFixture
from scripts.direct.verify_token_wait_test_support import VERIFY
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.build_folders_test_support import tool_folders


def cancellation_lines(output: str, command: str) -> list[re.Match[str]]:
    pattern = re.compile(
        re.escape(f"verify.sh: cancelled — the tree changed while {command} ran")
        + r"(?: \((?P<path>[^\n]+)\))?"
        + re.escape(f", so this result would be stale. Resubmit the {command} when your edits are done."),
    )
    return [match for line in output.splitlines() if (match := pattern.fullmatch(line)) is not None]

# Keep a real long-lived descendant: stopping only Cargo must fail cleanup.
CARGO = r'''
import json
import os
import subprocess
import sys
import signal
from pathlib import Path
''' + CARGO_MEND_DISPATCH_SOURCE + r'''

args = sys.argv[1:]
if args == ["mend", "--build-info"]:
    exec_fixture_cargo_mend(args[-1])
root = Path(os.environ["TEST_CONTROL"])
if "--version" in args:
    print("cargo fixture 1.0")
    raise SystemExit(0)
with (root / "events.jsonl").open("a") as events:
    events.write(json.dumps(args) + "\n")
if args[:1] == ["metadata"]:
    print(os.environ["TEST_METADATA"])
    raise SystemExit(0)
stage = ""
if args[:2] == ["nextest", "run"]:
    stage = "test"
elif args[:1] == ["clippy"]:
    stage = "fix" if "--fix" in args else "clippy"
elif args[:1] == ["mend"]:
    stage = "mend"
elif args[:2] == ["+nightly", "fmt"]:
    stage = "fmt"
elif args[:1] not in (["nextest"], ["test"]):
    raise SystemExit("unexpected cargo invocation: " + repr(args))
if stage == "clippy" and os.environ.get("TEST_FAIL_FIRST_JUDGMENT") == "1":
    judgment = root / "first-judgment"
    if not judgment.exists():
        judgment.touch()
        raise SystemExit(101)
if stage in os.environ.get("TEST_REWRITE_STAGES", "").split(","):
    marker = root / (stage + ".rewritten")
    if not marker.exists():
        source = Path(os.environ["PACKAGE_ROOT"]) / "sample/src/lib.rs"
        with source.open("a") as output:
            output.write("// " + stage + " rewrote an input\n")
        marker.touch()
        # The parent observes each rewrite before allowing the next stage.
        from scripts.direct.wait_for_test_state import wait_for_file
        wait_for_file(root / (stage + ".release"))
if stage == os.environ.get("TEST_BLOCK_STAGE", "test"):
    child = subprocess.Popen([sys.executable, "-c", "import os, signal; signal.alarm(int(os.environ[\"TEST_HANG_GUARD_SECS\"])); signal.pause()"])
    (root / "descendant.pid").write_text(str(child.pid))
    (root / "running").touch()
    if os.environ.get("TEST_FINISH") == "1":
        from scripts.direct.wait_for_test_state import wait_for_file
        wait_for_file(root / "release")
        child.terminate()
        child.wait(timeout=int(os.environ["TEST_HANG_GUARD_SECS"]))
    else:
        signal.alarm(int(os.environ["TEST_HANG_GUARD_SECS"]))
        signal.pause()
'''

MAC_RUNNER = r'''
import os
import signal
import sys
import time
from pathlib import Path

from scripts.lib.process_supervisor import launch

arguments = sys.argv[1:]
root = Path(os.environ["TEST_CONTROL"])
''' + ASSIGNED_RUNNER_SETUP + r'''
with launch([sys.executable, "-c", "import signal; signal.pause()"]) as child:
    (root / "descendant.pid").write_text(str(child.pid))
    (root / "mac-attempt").touch()
    (root / "running").touch()
    signal.pause()
'''

# Keep the built-in wait result. Report the runner's exit before Verify exits.
MAC_RUNNER_WAIT = r'''
unset BASH_ENV

wait() {
    # Use the PID that cancel_tree_run resolved, including its launch fallback.
    if [[ ${FUNCNAME[2]:-} == cancel_tree_run && ${FUNCNAME[1]:-} == collect_child &&
          -n ${runner_pid:-} && ${1:-} == "$runner_pid" ]]; then
        local status=0
        builtin wait "$@" || status=$?
        "$PY" "$TEST_MAC_EXIT_RECORDER" "$1" "$status" "$PLACEMENT_ASSIGNMENT_FILE" \
            > "$TEST_CONTROL/mac-exit-recorder.log" 2>&1
        return "$status"
    fi
    if [[ ${TEST_MAC_UNPUBLISHED_PID:-} == 1 && ${FUNCNAME[1]:-} == try_mac_test &&
          -n ${MAC_RUNNER_PID:-} && ${1:-} == "$MAC_RUNNER_PID" ]]; then
        # Give the cancellation trap the PID state from before publication.
        local MAC_RUNNER_PID="" MAC_RUNNER_LAUNCHING=1
        : > "$TEST_CONTROL/mac-runner-unpublished"
    fi
    builtin wait "$@"
}
'''

MAC_EXIT_RECORDER = r'''
import os
import signal
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

from scripts.build_queue import admission_client, admission_protocol as wire, execution_identity, placement
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib import process_start
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.mac_test import claim_state, mac_test

pid_text, status, assignment_path = sys.argv[1:]
runner_pid = int(pid_text)
signum = int(status) - 128
if signum != signal.SIGTERM:
    raise SystemExit(f"Mac runner exited with status {status} before cancellation")

root = Path(os.environ["TEST_CONTROL"])
descendant_pid = int((root / "descendant.pid").read_text())

def descendant_ended() -> bool:
    observed = process_start.process_start(descendant_pid)
    if isinstance(observed, process_start.Unreadable):
        raise SystemExit(f"Cannot read Mac runner descendant {descendant_pid}: {observed.reason}")
    return isinstance(observed, (process_start.Gone, process_start.Zombie))

try:
    wait_until(descendant_ended, root, TEST_HANG_GUARD_SECS, processes=(SimpleNamespace(pid=descendant_pid),))
except TimeoutError:
    raise SystemExit(f"Mac runner descendant {descendant_pid} survived cancellation")

assignment = admission_client.read_assignment(Path(assignment_path)).assignment
paths = claim_state.state_paths(assignment.destination.target)
with claim_state.locked(paths.lock):
    held, = [held for held in claim_state.read_claims(paths)
             if held.record["pid"] == runner_pid and held.record["attempt"] == assignment.attempt]
identity = claim_state.claim_identity(held.record)
reference = placement.ProviderClaimReference(assignment.destination.provider, assignment.destination.target,
    assignment.destination.scope, identity.claim_id, identity.episode, identity.attempt)
released = mac_test.release_exact_claims(paths, runner_pid, identity, "")
if not isinstance(released, mac_test.ClaimsReleased) or released.count != 1:
    raise SystemExit(f"Mac runner claim release failed: {released}")
reply = admission_client.report_execution(wire.ExecutionReport(uuid.uuid4().hex, assignment, reference,
    execution_identity.ExecutionEvidenceUnavailable("the private child has ended", time.time()),
    placement.AttemptCancelled("the source tree changed"), placement.DispatchPathSettled()))
if reply.assignment != assignment or reply.state != placement.ClosedAssignment("cancelled"):
    raise SystemExit(f"Admission did not accept the Mac cancellation report: {reply}")
(root / "mac-cancelled").write_text(str(signum))
'''


class VerifyTreeCancelFixture(VerifyTokenOwnershipFixture):
    admission: AdmissionFixture = cast(AdmissionFixture, cast(object, None))
    workspace: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    control: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    board: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def build_fixture(self) -> None:
        super().build_fixture()
        # This fixture's config reader enables tools but supplies no numeric
        # policies. An absent fix limit exercises verify's default budget.
        with (self.root / "lint-config.sh").open("a") as reader:
            _ = reader.write('_lint_config_raw() { :; }\n')
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        metadata = write_workspace(self.workspace)
        self.control = self.root / "control"
        self.control.mkdir()
        self.board = self.root / "board"
        stubs = self.root / "stubs"
        # All compilation tools stay private; only git is the real executable.
        git = shutil.which("git")
        assert git is not None
        (stubs / "git").unlink()
        (stubs / "git").symlink_to(git)
        self.write_tool(stubs / "cargo", CARGO)
        write_fixture_cargo_mend(stubs / "cargo-mend")
        self.write_shell_tool(stubs / "taplo", 'if [ "$1" = --version ]; then printf "taplo fixture 1.0\\n"; fi\n')
        self.write_shell_tool(stubs / "rustc", "printf 'rustc fixture\\n'\n")
        # Keep real heartbeat/board sleeps; only controlled memory transitions
        # use already-published routing readiness or the meminfo change event.
        sleep = shutil.which("sleep")
        assert sleep is not None
        (stubs / "sleep").unlink()
        self.write_shell_tool(stubs / "sleep",
            'if [ "$1" = "${BUILDLOG_MEM_POLL_S:-5}" ]; then\n'
            + '    if [ "${TEST_MEMORY_CHANGE_EVENT:-0}" = 1 ]; then exec python3 "$TEST_MEMORY_EVENT"; fi\n'
            + '    if [ -n "${TEST_ROUTING_READY_EVENT:-}" ]; then exec python3 "$TEST_WAIT_HELPER" "$TEST_ROUTING_READY_EVENT"; fi\n'
            + 'fi\nexec ' + shlex.quote(sleep) + ' "$@"\n')
        self.environment.update({
            "TEST_HANG_GUARD_SECS": str(TEST_HANG_GUARD_SECS),
            "PACKAGE_ROOT": str(self.workspace), "TEST_METADATA": json.dumps(metadata),
            "TEST_CONTROL": str(self.control), "VERIFY_TREE_WATCH_S": "0.2",
            "UNIT_RUN_DIR": str(self.board), "UNIT_SESSION_DIR": str(self.board),
            "UNIT_TEAM_ROLE": "test",
            "PYTHONPATH": str(VERIFY.resolve().parents[1] / "lib/python_startup"), "BUILDLOG_SYNC": "1",
            "PYTHONDONTWRITEBYTECODE": "1", "NEXTEST_TEST_THREADS": "4",
        })

    @override
    def setUp(self) -> None:
        super().setUp()
        self.workspace = self.root / "workspace"
        self.control = self.root / "control"
        self.board = self.root / "board"
        self.admission = caller_admission(self, self.root, self.environment)

        def provider(key: placement.HostEvidenceKey) -> placement.HostEvidence:
            if key.destination.provider == "local":
                paths = claim_state.StatePaths(self.root / "local-provider", key.destination.target, platform="linux")
            else:
                paths = claim_state.StatePaths(self.root / "mac-state", key.destination.target, registry_selected=True)
            return private_provider_evidence(self.admission, key, paths)

        self.admission.server.host_probe = provider
        _ = caller_provider_controls(self, self.admission)

    def release_lint_rewrites(self, process: ManagedProcess[str]) -> None:
        # Formatting runs before clippy fix, then runs again without rewriting.
        for stage in ("mend", "fmt", "fix"):
            self.wait_for_running(self.control / (stage + ".rewritten"), process)
            self.assertEqual(tool_folders(self.root / "tmp", "verify-tree"), [],
                             f"the watcher started during the {stage} rewrite")
            _ = (self.control / (stage + ".release")).touch()

    @staticmethod
    def write_tool(path: Path, code: str) -> None:
        startup = Path(__file__).resolve().parents[1] / "lib/python_startup/sitecustomize.py"
        bootstrap = f"import runpy, sys\nrunpy.run_path({str(startup)!r}, run_name='_fixture_python_startup')['select_checkout'](sys.argv)\n"
        _ = path.write_text(f"#!{sys.executable}\n" + bootstrap + code)
        path.chmod(0o755)

    @staticmethod
    def write_shell_tool(path: Path, code: str) -> None:
        _ = path.write_text("#!/bin/sh\n" + code)
        path.chmod(0o755)

    def start_verify(self, command: str, **extra: str) -> ManagedProcess[str]:
        return self._start_verify(command, False, extra)

    def start_supervised_verify(self, command: str, **extra: str) -> ManagedProcess[str]:
        return self._start_verify(command, True, extra)

    def _start_verify(self, command: str, supervised: bool, extra: dict[str, str]) -> ManagedProcess[str]:
        arguments = ["bash", str(VERIFY), command, "sample"]
        if supervised:
            record_path = self.control / "lint-run.json"
            record: RunRecord = {
                "run_id": "lint-run", "status": "running", "session_dir": str(self.board),
                "worker": "test", "staff_id": "fixture", "label": "lint cancellation",
                "command": arguments,
                "log": str(self.control / "lint-run.log"), "started_at": time.time(),
                "pid": 0, "director_dir": str(self.board), "done_message_file": "",
            }
            _ = record_path.write_text(json.dumps(record))
            # Use the real supervisor. Keep result delivery inside this fixture.
            supervisor = """
import os
import sys
from pathlib import Path
from unittest.mock import patch
from scripts.agents import detached_runs

def deliver_result(path: Path) -> int:
    return detached_runs.main(["deliver", str(path)])

with (patch.object(detached_runs, "deliver", return_value="private fixture"),
      patch.object(detached_runs, "deliver_in_fresh_process", side_effect=deliver_result),
      patch.object(detached_runs.staff, "local_snapshot", return_value=detached_runs.staff.StaffSnapshot(()))):
    raise SystemExit(detached_runs.main(["supervise", sys.argv[1]]))
"""
            arguments = [str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", supervisor, str(record_path)]
        process = self.enterContext(launch_process(arguments,
                                   cwd=self.workspace, env={**self.environment, **extra},
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        return process

    @override
    def wait_for_running(self, path: Path, process: ManagedProcess[str] | ManagedProcess[bytes]) -> None:
        try:
            super().wait_for_running(path, process)
        except (AssertionError, TimeoutError):
            if process.poll() is not None:
                output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                self.fail(f"verify exited before {path.name}: {output!r} {errors!r}")
            raise

    def cargo_calls(self) -> list[list[str]]:
        return [cast(list[str], json.loads(line)) for line in
                (self.control / "events.jsonl").read_text().splitlines()]

    def edit_source(self) -> None:
        source = self.workspace / "sample/src/lib.rs"
        _ = source.write_text(source.read_text() + "// caller edited during cargo\n")

    def assert_resources_held(self) -> None:
        self.assertTrue((self.board / "locks/cargo.d").is_dir(), "test did not take the cargo token")
        self.assertTrue(self.admission.server.reservations,
                        "test did not take memory admission")

    def assert_resources_released(self) -> None:
        self.assertFalse((self.board / "locks/cargo.d").exists(), "cancel kept the token")
        self.assertEqual(list((self.board / "token_waiters").glob("*")), [], "cancel kept its queue place")
        reservations = list(self.admission.caller_reservations())
        self.assertEqual(reservations, [], "cancel kept memory admission")
        self.assertEqual(self.admission.server.waiters, {}, "cancel kept a memory queue place")
        self.assertEqual(list((self.root / "verify-steps").glob("*.json")), [], "cancel kept its active step")
        pid = int((self.control / "descendant.pid").read_text())
        state = subprocess.run(["ps", "-p", str(pid), "-o", "stat="],
                               env=verify_test_environment(),
                               capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS).stdout.strip()
        self.assertTrue(not state or state.startswith("Z"), f"cargo descendant {pid} survived: {state}")

    def assert_no_cache_verdict(self) -> None:
        for suffix in ("*.pass", "*.fail"):
            self.assertEqual(list((self.board / "verify_cache").glob(suffix)), [],
                             "cancelled run recorded a cache verdict")

    def assert_cancelled(self, process: ManagedProcess[str], command: str) -> re.Match[str]:
        output, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 77, output + errors)
        matches = cancellation_lines(output + errors, command)
        self.assertEqual(len(matches), 1, output + errors)
        self.assert_no_cache_verdict()
        try:
            self.assert_resources_released()
        except AssertionError as failure:
            self.fail(f"{failure}\nverify output: {output}\nverify errors: {errors}")
        records = self.records()
        self.assertEqual(len(records), 1, records)
        self.assertEqual((records[0].get("outcome"), records[0].get("status")), ("cancelled", 77), records)

        return matches[0]

    def mac_environment(self, *, local_first: bool = False) -> dict[str, str]:
        runner = self.root / "mac-runner.py"
        self.write_tool(runner, MAC_RUNNER)
        recorder = self.root / "mac-exit-recorder.py"
        self.write_tool(recorder, MAC_EXIT_RECORDER)
        wait_hook = self.root / "mac-runner-wait.sh"
        _ = wait_hook.write_text(MAC_RUNNER_WAIT)
        self.write_tool(self.root / "stubs/ssh", 'print("free_gib=1000\\nhost=test-mac\\nrc=0")\n')
        settings = self.root / "mac-settings.conf"
        _ = write_config_fixture(settings, f"offload=on\nlinux_only.{self.workspace.name}=\n", template="mac_test")
        targets = self.root / "build_targets.conf"
        order = "natedev,mac" if local_first else "mac,natedev"
        _ = targets.write_text(f"targets={order}\nkind.mac=ssh\nplatform.mac=macos\n"
                               + f"settings.mac={settings.name}\nkind.natedev=local\nplatform.natedev=linux\n")
        state = self.root / "mac-state"
        self.environment.update({"MAC_TEST_STATE_DIR": str(state), "CONF_DIR": str(settings.parent),
            "TEST_REAL_RECORD": str(VERIFY.parent.parent / "buildlog/record.py"),
            "TEST_RUNNER_STATE": str(self.control)})
        return {"VERIFY_MAC_RUNNER": str(runner), "BASH_ENV": str(wait_hook), "TEST_MAC_EXIT_RECORDER": str(recorder),
                "MAC_TEST_CONFIG": str(settings), "CONF_DIR": str(settings.parent)}

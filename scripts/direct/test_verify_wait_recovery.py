"""Check recovery after Verify dies at either exec boundary."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import signal
import unittest
from unittest.mock import patch
from typing import ClassVar, NamedTuple, cast, override

from scripts.direct.recorder_fixture import invoke_recorder
from scripts.direct.verify_mac_offload_test_support import RUNNER_STUB
from scripts.direct.verify_step_routes_test_support import VerifyStepRoutesFixture
from scripts.lib import build_folders
from scripts.lib.process_start import Started, process_start
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


STOP_AT_HANDOFF = r'''
set -T
stop_at_handoff() {
    if [[ "$0" == */wait.sh && "$TEST_GAP_SIDE" == resume && -s "$TEST_GAP_RECORD" &&
            "$BASH_COMMAND" == 'eval "exec $finish"' ]]; then
        kill -KILL "$$"
    fi
    [[ "${VERIFY_WAIT_KIND:-}" == "$TEST_GAP_KIND" ]] || return 0
    case "$BASH_COMMAND" in
        'VERIFY_WAIT_RECOVERY_FILE='*)
            if [[ "$TEST_GAP_PHASE" == 1 ]]; then phase_wait_start memory "memory admission"; fi
            ;;
        'exec env -u SHELLOPTS "$BASH" "$waiter"'*)
            printf '%s\n' "$VERIFY_WAIT_RECOVERY_FILE" > "$TEST_GAP_RECORD"
            if [[ -n "${TEST_GAP_SEED_CLAIM:-}" ]]; then
                "$TEST_REAL_PYTHON" "$TEST_GAP_SEED_CLAIM" "$VERIFY_WAIT_RECOVERY_FILE"
            fi
            if [[ "$TEST_GAP_SIDE" == wait ]]; then kill -KILL "$$"; fi
            ;;
    esac
    return 0
}
trap stop_at_handoff DEBUG
'''

SEED_CLAIM = """from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys

wait = json.loads(Path(sys.argv[1]).read_text())
claim = Path(os.environ["TEST_GAP_CLAIM"])
claim.parent.mkdir(parents=True, exist_ok=True)
assert wait["runner_start"]
claim.write_text(json.dumps(dict(claim_id="fixture", episode="fixture", attempt="1",
    pid=int(wait["runner"]), proc_start=wait["runner_start"], submitting_session="fixture", remote_host="test-mac",
    what="fixture check", worktree=wait["repository"], since=datetime.now(timezone.utc).isoformat())))
"""


class RecoveryResult(NamedTuple):
    step_exists: bool
    state_exists: bool
    diagnostics_exist: bool


class VerifyWaitRecoveryTests(VerifyStepRoutesFixture):
    recovery: ClassVar[RecoveryResult | None] = None

    @override
    def setUp(self) -> None:
        super().setUp()
        fixture = self.fixture
        (Path(fixture.environment["BUILD_HOLD_DIR"]) / "other").unlink()
        fixture.environment.update({"UNIT_RUN_DIR": str(fixture.board), "UNIT_TEAM_ROLE": "test"})

    def run_at_gap(self, arguments: tuple[str, ...], *, side: str = "wait", kind: str = "local-step",
                   phase: bool = False, extra: dict[str, str] | None = None) -> tuple[Path, dict[str, str]]:
        root = self.fixture.root
        hook = root / "stop-at-handoff.sh"
        _ = hook.write_text(STOP_AT_HANDOFF)
        observed = root / "stopped-wait"
        process = self.fixture.start_verify(*arguments, extra={
            "BASH_ENV": str(hook), "TEST_GAP_KIND": kind, "TEST_GAP_SIDE": side,
            "TEST_GAP_RECORD": str(observed), "TEST_GAP_PHASE": str(int(phase)), **(extra or {}),
        })
        try:
            status = process.wait(timeout=TEST_HANG_GUARD_SECS)
            if status != -signal.SIGKILL:
                result = self.fixture.finish_verify(process)
                self.fail(f"Verify exited {status}: {result.stdout}{result.stderr}")
        finally:
            self.fixture.stop_verify(process)
        record = Path(observed.read_text().strip())
        wait = cast(dict[str, str], json.loads(record.read_text()))
        self.assertEqual(wait["kind"], kind)
        self.assertTrue(wait["start"])
        return record, wait

    def check_next_call(self, record: Path) -> None:
        result = self.run_verify("check", "sample", "--target", "natedev")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(record.exists(), result.stdout + result.stderr)

    def test_a_dead_wait_releases_the_temporary_folder_lock(self) -> None:
        self.prepare_repository()
        fixture = self.fixture
        with patch.dict(os.environ, fixture.environment, clear=True):
            output = build_folders.output_path("fixture", "test", "worktree")
        output.parent.mkdir(parents=True)
        target = fixture.root / "target"
        _ = target.rename(output)
        target.symlink_to(output)
        fixture.board.mkdir(exist_ok=True)
        (fixture.board / "test-prompt.txt").touch()
        record, wait = self.run_at_gap(("--session-dir", str(fixture.board), "check", "sample", "--target", "natedev"),
                                       extra={"CODEX_THREAD_ID": ""})
        self.assertTrue(wait["temp"])
        temporary = Path(wait["temp"])
        with temporary.with_name(temporary.name + ".lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.check_next_call(record)
        self.assertFalse(temporary.exists())

    def test_a_dead_wait_releases_the_cargo_token(self) -> None:
        self.prepare_repository()
        record, wait = self.run_at_gap(("check", "sample", "--target", "natedev"))
        self.assertTrue(wait["board"])
        holder = Path(wait["board"]) / "locks/cargo.d/holder_pid"
        self.assertEqual(holder.read_text().strip(), wait["owner"])
        self.check_next_call(record)
        self.assertFalse(holder.exists())

    def resume_recovery(self) -> RecoveryResult:
        cls = type(self)
        if cls.recovery is None:
            record, wait, diagnostics = self.stopped_exit_diagnostics()
            step = Path(wait["step_record"])
            self.assertTrue(step.is_file())
            self.check_next_call(record)
            cls.recovery = RecoveryResult(step.exists(), Path(wait["step_state"]).exists(), diagnostics.exists())
            cls.addClassCleanup(setattr, cls, "recovery", None)
        return cls.recovery

    def test_a_dead_wait_removes_the_step_record(self) -> None:
        result = self.resume_recovery()
        self.assertFalse(result.step_exists)
        self.assertFalse(result.state_exists)

    def stopped_exit_diagnostics(self) -> tuple[Path, dict[str, str], Path]:
        self.prepare_repository()
        record, wait = self.run_at_gap(("check", "sample", "--target", "natedev"), side="resume")
        diagnostics, = Path(self.fixture.environment["TMPDIR"]).glob("verify-exit.*")
        self.assertTrue(diagnostics.is_file())
        self.assertEqual(wait["exit_diagnostics"], str(diagnostics))
        return record, wait, diagnostics

    def test_a_dead_wait_removes_exit_diagnostics(self) -> None:
        self.assertFalse(self.resume_recovery().diagnostics_exist)

    def test_a_live_owner_keeps_exit_diagnostics(self) -> None:
        record, wait, diagnostics = self.stopped_exit_diagnostics()
        start = process_start(os.getpid())
        assert isinstance(start, Started)
        # Verify puts the process id of the owner in the file name.
        diagnostics = diagnostics.rename(diagnostics.with_name(f"verify-exit.{os.getpid()}{diagnostics.suffix}"))
        _ = record.write_text(json.dumps({**wait, "owner": str(os.getpid()), "start": start.start,
                                          "exit_diagnostics": str(diagnostics)}))
        result = self.run_verify("check", "sample", "--target", "natedev")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(record.is_file())
        self.assertTrue(diagnostics.is_file())

    def test_a_reused_owner_pid_does_not_keep_exit_diagnostics(self) -> None:
        record, wait, diagnostics = self.stopped_exit_diagnostics()
        pid = os.getpid()
        start = process_start(pid)
        assert isinstance(start, Started)
        self.assertNotEqual(start.start, wait["start"])
        # Both saved records have the reused PID and the old start identity.
        step = Path(wait["step_record"])
        step_data = cast(dict[str, object], json.loads(step.read_text()))
        _ = step.write_text(json.dumps({**step_data, "pid": pid}))
        _ = record.write_text(json.dumps({**wait, "owner": str(pid)}))
        self.check_next_call(record)
        self.assertFalse(diagnostics.exists())

    def test_a_dead_wait_closes_progress_history(self) -> None:
        self.prepare_repository()
        fixture = self.fixture
        fixture.environment.update({"UNIT_HISTORY_DIR": str(fixture.root / "history"), "UNIT_SYNC_WRITES": "0",
                                    "USER_ZONE": "UTC", "UNIT_PHASE_ID": "", "CODEX_THREAD_ID": ""})
        for args in (["start-run", "--working-dir", str(fixture.root),
                      "--main-family", "codex", "--main-model", "fixture-model", "--main-session-id", "fixture-director"],
                     ["start-phase", "--phase-id", "2", "--phase-title", "Verify"]):
            result = invoke_recorder([*args, "--session-dir", str(fixture.board)], fixture.environment, fixture.root)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        record, wait = self.run_at_gap(("check", "sample", "--target", "natedev"), phase=True)
        wait_id = wait["wait_ids"].strip()
        self.assertTrue(wait_id)
        self.check_next_call(record)
        state = cast(dict[str, str], json.loads((fixture.board / "progress_history_state.json").read_text()))
        events = [cast(dict[str, object], json.loads(line))
                  for line in Path(state["history_file"]).read_text().splitlines()]
        self.assertTrue(any(event.get("event_type") == "wait_finished" and event.get("wait_id") == wait_id
                            for event in events), events)

    def test_a_dead_wait_releases_the_mac_runner_claim(self) -> None:
        from scripts.mac_test import claim_state

        self.prepare_repository()
        fixture = self.fixture
        fixture.write_executable(Path(fixture.environment["VERIFY_MAC_RUNNER"]), RUNNER_STUB)
        # Force recovery to request a leftover count even if the runner has not saved its claim.
        seed = fixture.root / "seed-claim.py"
        _ = seed.write_text(SEED_CLAIM)
        with patch.dict(os.environ, fixture.environment, clear=True):
            claim = claim_state.state_paths("mac").run
        record, _ = self.run_at_gap(("check", "sample", "--target", "mac"), kind="mac-runner",
                                    extra={"TEST_RUNNER_HOLD": "1", "TEST_GAP_SEED_CLAIM": str(seed),
                                           "TEST_GAP_CLAIM": str(claim)})
        self.assertTrue(claim.is_file())
        self.check_next_call(record)
        self.assertFalse(claim.exists())

    def test_a_dead_placement_wait_removes_the_queue_row(self) -> None:
        from scripts.build_queue import admission_protocol as wire, admission_service as service
        from scripts.build_queue.admission_test_support import caller_admission

        self.prepare_repository()
        fixture = self.fixture
        admission = caller_admission(fixture, fixture.root, fixture.environment)
        previous = admission.server.handle_request
        owners: set[tuple[int, str]] = set()

        def observe(request: wire.Request, connection: service.Connection | service.NoConnection = service.NO_CONNECTION
                    ) -> list[wire.Reply]:
            replies = previous(request, connection)
            if isinstance(request, wire.PlacementRequest):
                owners.update((row.owner.pid, row.owner.start_time) for row in admission.server.places.values())
            return replies

        with patch.object(admission.server, "handle_request", side_effect=observe):
            record, wait = self.run_at_gap(("check", "sample", "--target", "mac"), kind="placement-release",
                                           extra={"TEST_RUNNER_BUSY_UNTIL": str(fixture.runner_state / "not-free")})
        owner = int(wait["owner"]), wait["start"]
        self.assertIn(owner, owners)
        with admission.loop_turn():
            self.assertFalse(service.owner_may_be_live(admission.proc.owner_start(owner[0]), owner[1]))
            # Handle the ready pidfd event before checking the saved place.
            admission.server.run_once(0)
            live = {(row.owner.pid, row.owner.start_time) for row in admission.server.places.values()}
        self.assertNotIn(owner, live)
        self.check_next_call(record)

    def test_a_dead_wait_removes_the_tree_watch(self) -> None:
        self.prepare_repository()
        record, wait = self.run_at_gap(("test", "sample", "--target", "natedev", "--no-cache"), side="resume")
        self.assertTrue(wait["tree"])
        tree = Path(wait["tree"])
        self.assertTrue(tree.is_dir())
        self.check_next_call(record)
        self.assertFalse(tree.exists())


if __name__ == "__main__":
    _ = unittest.main()

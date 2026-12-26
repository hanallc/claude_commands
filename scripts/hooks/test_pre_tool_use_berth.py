"""Test Claude edit attribution against a fixture cargo-berth."""
from __future__ import annotations

import io
import json
import os
import runpy
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable
from contextlib import chdir, redirect_stderr, redirect_stdout, suppress
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol, cast, final, override
from unittest import mock

from scripts.berth import holders, work_name
from scripts.direct import phase_reservation
from scripts.direct.test_phase_reservation import isolate_fixture_git
from scripts.hooks import berth_edit_check
from scripts.lib import berth_board, berth_bound, hook_limit, unit_runs
from scripts.lib.git_test_support import commit_repository
from scripts.production import staff


class _Decide(Protocol):
    def __call__(self, raw: str, *, claude: bool) -> int: ...


def wait_for_the_limit(*_arguments: object, **_options: object) -> berth_edit_check.EditCheck:
    """Do not answer, so the time limit of the hook ends this check."""
    time.sleep(600)
    raise AssertionError("no time limit ended this check")


def slow_check(*_arguments: object, **_options: object) -> berth_edit_check.EditCheck:
    """Allow the edit after a short wait."""
    time.sleep(0.5)
    return berth_edit_check.EditCheck()


@final
class ClaudeBerthTests(unittest.TestCase):
    folder: Path = Path()
    repo: Path = Path()
    session_dir: Path = Path()
    calls: list[tuple[list[str], str, object]] = []
    head = ""
    record = staff.StaffSnapshot(())
    protected_tip = ""
    board_status = ""
    claimed_reservation = "r1"
    second_board_fails = False
    native_status = 0
    native_waits = False
    fail_all_calls = False
    fail_after_release = False
    release_failure: tuple[str, str] | OSError | subprocess.TimeoutExpired | None = None

    @override
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        isolate_fixture_git(self, self.folder)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.folder)})))
        self.repo = self.folder / "repo"
        self.session_dir = self.folder / "run"
        self.session_dir.mkdir()
        _ = subprocess.run(["git", "init", "-qb", "main", str(self.repo)], check=True, capture_output=True)
        _ = subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Fixture",
                            "-c", "user.email=fixture@example.test", "commit", "--allow-empty", "-qm", "Base"],
                           check=True, capture_output=True)
        self.head = phase_reservation.commit_id(self.repo, "HEAD")
        owner = staff.StaffRow(staff.StaffId("owner"), "unit", "fixture.unit with space", staff.StaffRoot(),
                               current_session=staff.StaffId("fixture-session"), run=staff.OpenRun(self.session_dir),
                               worktree=staff.PresentWorktree("natedev", self.repo))
        self.record = staff.StaffSnapshot(rows=(owner,))
        self.protected_tip = ""
        _ = self.enterContext(mock.patch.object(staff, "local_snapshot", return_value=self.record))
        _ = self.enterContext(mock.patch.object(staff, "snapshot", return_value=self.record))
        _ = self.enterContext(mock.patch.object(staff, "record_path", return_value=self.folder / "staff.json"))
        self.calls = []
        original = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[0] != "cargo-berth":
                return original(command, **options)
            environment = cast(dict[str, str], options.get("env") or os.environ)
            self.calls.append((command[1:], environment.get(work_name.SESSION_ENVIRONMENT, ""), options.get("input")))
            if self.fail_all_calls and isinstance(self.release_failure, Exception):
                raise self.release_failure
            if command[1] == "hook":
                if self.native_waits:
                    time.sleep(600)
                return subprocess.CompletedProcess(command, self.native_status, "", "")
            acquired = {"reservation_id": self.claimed_reservation,
                        "coordination_run_id": self.claimed_reservation.replace("r", "c"), "phase_start_head": self.head,
                        "session_mapping_publication": {"status": "published"}}
            if command[1] == "claim":
                status, data = "claimed", acquired
            elif command[1] == "board":
                if self.board_status == "unavailable":
                    return subprocess.CompletedProcess(command, 1, "", "cannot confirm on board")
                if command[2:] == ["--json"]:
                    return subprocess.CompletedProcess(command, 0, json.dumps({
                        "output_contract_version": 6, "verb": "board", "status": "unconfigured",
                        "payload": {"kind": "no_facts"}}), "")
                if self.board_status == phase_reservation.LEDGER_UNREADABLE:
                    return subprocess.CompletedProcess(command, 4, json.dumps(
                        {"status": self.board_status, "message": "no ledger", "payload": {"kind": "no_facts"}}), "")
                if self.board_status == phase_reservation.UNKNOWN_RESERVATION:
                    return subprocess.CompletedProcess(command, 5, json.dumps(
                        {"status": "invalid_input", "message": "Reservation r1 does not exist.", "payload": {
                            "data": {"reservation_id": "r1", "status": self.board_status}}}), "")
                status = self.board_status or ("outstanding" if self.protected_tip else "active")
                data = {"reservation_id": "r1", "lifecycle": {
                    "status": status, "protected_tip": self.protected_tip}}
                if "r2" in command:
                    if self.second_board_fails:
                        return subprocess.CompletedProcess(command, 1, "", "cannot read r2")
                    data = {"reservation_id": "r2", "lifecycle": {"status": phase_reservation.ACTIVE}}
            elif command[1] == "release":
                if self.fail_after_release:
                    self.board_status = "unavailable"
                if isinstance(self.release_failure, Exception):
                    raise self.release_failure
                if self.release_failure is not None:
                    return subprocess.CompletedProcess(command, 1, *self.release_failure)
                self.protected_tip = phase_reservation.commit_id(cast(Path, options["cwd"]), "HEAD")
                status, data = "outstanding", {"reservation_id": "r1", "protected_tip": self.protected_tip}
            else:
                status, data = "clear", {"acquisition": acquired}
            result = {"status": status, "payload": {"kind": command[1], "data": data}}
            return subprocess.CompletedProcess(command, 0, json.dumps(result), "")

        _ = self.enterContext(mock.patch.object(subprocess, "run", side_effect=run))

    def decide(self, raw: str, *, claude: bool) -> int:
        hook = Path(__file__).with_name("pre-tool-use-berth.py")
        decide = cast(_Decide, runpy.run_path(str(hook))["decide"])
        return decide(raw, claude=claude)

    def payload(self, session: str = "fixture-session", *, cwd: Path | None = None, path: Path | None = None) -> str:
        return json.dumps({"session_id": session, "cwd": str(cwd or self.repo), "tool_name": "Edit",
                           "tool_input": {"file_path": str(path or self.repo / "example.txt")}})

    def test_claude_groups_only_the_new_holders_even_without_a_board(self) -> None:
        def edit(paths: list[str], *ids: str) -> str:
            orders = holders.default_orders(self.repo, paths, answered=ids, after=())
            answer = berth_edit_check.EditCheck(default_orders=tuple(orders))
            output = io.StringIO()
            with mock.patch.object(berth_edit_check, "check_edit", return_value=answer), redirect_stdout(output):
                self.assertEqual(self.decide(self.payload(), claude=True), 0)
            return output.getvalue()

        self.assertIn("reservation r2", edit(["a"], "r2"))
        self.assertIn("reservation r3", edit(["b"], "r3"))
        self.assertIn("a: held by reservation r3. b: held by reservation r2.", edit(["a", "b"], "r2", "r3"))
        self.assertEqual(edit(["a", "b"], "r2", "r3"), "")

    def test_the_edit_uses_the_open_work_in_its_folder(self) -> None:
        other = self.folder / "other"
        _ = subprocess.run(["git", "init", "-qb", "main", str(other)], check=True, capture_output=True)
        for phase, root in (("1", other), ("2", self.repo)):
            directory = phase_reservation.phase_directory(self.session_dir, phase)
            _ = phase_reservation.enroll(directory, phase, "board_ready")
            _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(root) + "\n")
            _ = (directory / phase_reservation.BASELINE_FILE).write_text(self.head + "\n")
            start = datetime(2026, 12, 5, 12, 13, int(phase), tzinfo=timezone.utc)
            _ = (directory / work_name.WORK_NAME_FILE).write_text(work_name.make_work_name(self.record.rows[0].name, start, ()))
        self.assertEqual(self.decide(self.payload(cwd=other), claude=True), 0)
        self.assertEqual(self.calls,
                         [
                             (["claim", "--head", self.head, "--path", "file:example.txt", "--json"],
                              "fixture.unit with space.2026-12-05.12:13:02", None),
                             (["check", "--path", "file:example.txt", "--json"],
                              "fixture.unit with space.2026-12-05.12:13:02", None),
                         ])
        self.assertEqual(phase_reservation.read_state(phase_reservation.phase_directory(self.session_dir, "2"))["kind"],
                         phase_reservation.ACTIVE)

    def test_a_first_edit_in_a_folder_starts_adhoc_work(self) -> None:
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        phase, = phase_reservation.open_phases(self.session_dir)
        name = work_name.read_work_name(phase.directory)
        self.assertEqual(phase.worktree.root, self.repo)
        self.assertTrue(work_name.has_start_time(name))
        self.assertEqual([call[0][0] for call in self.calls], ["claim", "check"])
        self.assertEqual([call[1] for call in self.calls], [name, name])
        self.assertEqual(phase_reservation.read_state(phase.directory)["kind"], phase_reservation.ACTIVE)
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        self.assertEqual([call[0][0] for call in self.calls], ["claim", "check", "check"])

    def test_a_non_unit_session_passes_its_native_session_to_the_engine_hook(self) -> None:
        payload = self.payload("producer-session")
        with mock.patch.dict(os.environ):
            _ = os.environ.pop(work_name.SESSION_ENVIRONMENT, None)
            self.assertEqual(self.decide(payload, claude=True), 0)
        self.assertEqual(self.calls, [(["hook", "pre-tool-use"], "", payload)])

    def test_a_claude_unit_edit_without_a_scope_runs_the_native_hook(self) -> None:
        outside = self.folder / "outside.txt"
        payload = self.payload(path=outside)
        self.assertEqual(self.decide(payload, claude=True), 0)
        self.assertEqual([(args, raw) for args, _, raw in self.calls], [(["hook", "pre-tool-use"], payload)])

    def test_a_codex_worker_uses_the_director_to_find_a_lost_legacy_record(self) -> None:
        unit = self.record.rows[0]
        worker = staff.StaffRow(staff.StaffId("worker"), "worker", "impl", staff.ReportsTo(unit.id),
                                current_session=staff.StaffId("codex-worker"))
        _ = (self.session_dir / "progress_history_state.json").write_text(json.dumps({
            "owner_staff_id": unit.id, "open_phases": [{"id": "3", "status": "active"}],
        }))
        self.map_reservation(work_name.legacy_work_name(unit.current_session, "3"))
        payload = json.dumps({"session_id": worker.current_session, "cwd": str(self.repo), "tool_name": "apply_patch",
                              "tool_input": {"command": "*** Add File: example.txt\n+example\n"}})
        with (mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((unit, worker))),
              mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": unit.current_session,
                                           "UNIT_RUN_DIR": "", phase_reservation.BOUND_PHASE_ENVIRONMENT: "0"}),
              mock.patch.object(unit_runs, "open_run", return_value=self.session_dir) as open_run,
              mock.patch("sys.stdout", new_callable=io.StringIO) as output):
            self.assertEqual(self.decide(payload, claude=False), 0)
        open_run.assert_called_once_with(unit.current_session)
        self.assertIn("phase reservation record missing", output.getvalue())
        self.assertEqual(self.calls, [])

    def test_an_error_in_the_claude_edit_check_exits_two(self) -> None:
        hook = Path(__file__).with_name("pre-tool-use-berth.py")
        main = cast(Callable[[], int], runpy.run_path(str(hook))["main"])
        with (mock.patch("sys.argv", [str(hook), "--claude"]),
              mock.patch("sys.stdin", io.StringIO(self.payload())),
              mock.patch.dict(os.environ, {phase_reservation.BOUND_PHASE_ENVIRONMENT: "1"}),
              mock.patch.object(berth_edit_check, "check_edit", side_effect=RuntimeError("fixture error")),
              mock.patch.object(hook_limit, "process_age", return_value=0.0),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(main(), 2)
        self.assertIn("fixture error", errors.getvalue())
        self.assertEqual(self.calls, [])

    def refusal(self, payload: str) -> str:
        """Run the hook for Claude and return the reason of its one answer, a refusal."""
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.decide(payload, claude=True), 0)
        answer = cast(dict[str, dict[str, str]], json.loads(output.getvalue()))["hookSpecificOutput"]
        self.assertEqual(answer["permissionDecision"], "deny")
        return answer["permissionDecisionReason"]

    def test_a_check_that_does_not_finish_refuses_the_claude_edit(self) -> None:
        # List 6170: Claude allows an edit when its hook does not end in time.
        self.native_waits = True
        with mock.patch.object(berth_bound, "CLAUDE_EDIT_SECONDS", 1):
            self.assertIn("did not finish in 1 seconds", self.refusal(self.payload("producer-session")))
            with mock.patch.object(berth_edit_check, "check_edit", wait_for_the_limit):
                self.assertIn("did not finish in 1 seconds", self.refusal(self.payload()))

    def test_codex_and_claude_have_their_own_limit_that_counts_a_slow_start(self) -> None:
        self.assertGreater(hook_limit.process_age(), 0)
        hook = Path(__file__).with_name("pre-tool-use-berth.py")
        main = cast(Callable[[], int], runpy.run_path(str(hook))["main"])

        def answer(age: float, *arguments: str) -> str:
            with (mock.patch("sys.argv", [str(hook), *arguments]), mock.patch("sys.stdin", io.StringIO(self.payload())),
                  mock.patch.object(hook_limit, "process_age", return_value=age),
                  mock.patch.object(berth_edit_check, "check_edit", slow_check),
                  redirect_stdout(io.StringIO()) as output):
                self.assertEqual(main(), 0)
            return output.getvalue()

        # Codex ends its hook after 30 seconds. Claude waits, so the same slow check can finish there.
        self.assertIn("did not finish in 25 seconds", answer(26))
        self.assertEqual(answer(26, "--claude"), "")
        self.assertIn("did not finish in 90 seconds", answer(91, "--claude"))

    def test_a_cleanup_that_drops_the_alarm_does_not_stop_the_time_limit(self) -> None:
        with self.assertRaises(hook_limit.OutOfTime), hook_limit.time_limit(time.monotonic()):
            with suppress(hook_limit.OutOfTime):
                time.sleep(600)
            time.sleep(600)

    def test_a_fault_in_the_time_limit_stops_no_edit(self) -> None:
        with (mock.patch.dict(sys.modules, {"scripts.lib.hook_limit": None}), redirect_stdout(io.StringIO()) as output):
            self.assertEqual(self.decide(self.payload(), claude=True), 0)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual([call[0][0] for call in self.calls], ["claim", "check"])

    def test_no_cargo_berth_command_of_a_claude_edit_makes_a_network_read(self) -> None:
        # List 5687: the calls get the environment of this process, or a copy of it.
        hook = Path(__file__).with_name("pre-tool-use-berth.py")
        _ = os.environ.pop("CARGO_BERTH_NO_REMOTE_READ", None)
        run, seen = subprocess.run, list[tuple[str, str | None]]()

        def read(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[0] == "cargo-berth":
                environment = cast(dict[str, str], options.get("env") or os.environ)
                seen.append((command[1], environment.get("CARGO_BERTH_NO_REMOTE_READ")))
            return cast(Callable[..., subprocess.CompletedProcess[str]], run)(command, **options)

        for session in ("fixture-session", "producer-session"):
            main = cast(Callable[[], int], runpy.run_path(str(hook))["main"])
            with (mock.patch("sys.argv", [str(hook), "--claude"]), mock.patch("sys.stdin", io.StringIO(self.payload(session))),
                  mock.patch.object(subprocess, "run", side_effect=read), redirect_stdout(io.StringIO())):
                self.assertEqual(main(), 0)
        self.assertEqual(seen, [("claim", "1"), ("check", "1"), ("hook", "1")])

    def test_a_check_with_no_alarm_has_no_limit(self) -> None:
        # List 6170: the check must also run when the system refuses the handler or the timer.
        before = signal.getsignal(signal.SIGALRM)
        for name in ("signal", "setitimer"):
            with self.subTest(name=name):
                self.calls.clear()
                with (redirect_stdout(io.StringIO()) as output,
                      mock.patch.object(signal, name, side_effect=ValueError("fixture"))):
                    self.assertEqual(self.decide(self.payload(), claude=True), 0)
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(self.calls[-1][0][0], "check")
                self.assertEqual(signal.getsignal(signal.SIGALRM), before)

    def test_a_producer_uses_the_native_hook_after_an_import_or_staff_error(self) -> None:
        self.native_status = 7
        payload = self.payload("producer-session")
        with mock.patch.dict(os.environ, {phase_reservation.BOUND_PHASE_ENVIRONMENT: "0"}):
            with mock.patch.dict(sys.modules, {"scripts.hooks": None}):
                self.assertEqual(self.decide(payload, claude=True), 7)
            with mock.patch.object(staff, "local_snapshot", side_effect=RuntimeError("fixture staff error")):
                self.assertEqual(self.decide(payload, claude=True), 7)
        self.assertEqual([(argv, raw) for argv, _, raw in self.calls], [(["hook", "pre-tool-use"], payload)] * 2)

    def test_a_berth_bound_import_error_uses_the_hook_failure_rules(self) -> None:
        self.native_status = 7
        payload = self.payload()
        with mock.patch.dict(sys.modules, {"scripts.lib.berth_bound": None}):
            with mock.patch.dict(os.environ, {phase_reservation.BOUND_PHASE_ENVIRONMENT: "0"}):
                self.assertEqual(self.decide(payload, claude=True), 7)
            with (mock.patch.dict(os.environ, {phase_reservation.BOUND_PHASE_ENVIRONMENT: "1"}),
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(self.decide(payload, claude=True), 2)
            with mock.patch("sys.stdout", new_callable=io.StringIO) as output:
                self.assertEqual(self.decide(payload, claude=False), 0)
        self.assertIn("scripts.lib.berth_bound", errors.getvalue())
        self.assertIn('"permissionDecision": "deny"', output.getvalue())
        self.assertEqual([(argv, raw) for argv, _, raw in self.calls], [(["hook", "pre-tool-use"], payload)])

    def test_the_claude_wrapper_passes_the_python_exit_status(self) -> None:
        source = Path(__file__).resolve().parents[1] / "berth" / "install" / "hooks" / "berth_pre_edit.sh"
        scripts = self.folder / "scripts"
        wrapper = scripts / "berth" / "install" / "hooks" / source.name
        wrapper.parent.mkdir(parents=True)
        _ = shutil.copyfile(source, wrapper)
        shim = scripts / "lib" / "py"
        engine = self.folder / "bin" / "cargo-berth"
        for script in (shim, engine):
            script.parent.mkdir()
            _ = script.write_text("#!/bin/sh\nexit 7\n")
            script.chmod(0o700)
        result = subprocess.run(["bash", str(wrapper)], capture_output=True,
                                env={**os.environ, "PATH": f"{engine.parent}:{os.environ['PATH']}",
                                     "CARGO_BERTH_BYPASS": "0"}, check=False)
        self.assertEqual(result.returncode, 7, result.stderr)

    def map_reservation(self, *names: str) -> None:
        ledger = self.repo / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir(exist_ok=True)
        _ = (ledger / phase_reservation.SESSION_MAP_FILE).write_text(json.dumps({"identities": {
            name: {"reservation_id": self.claimed_reservation,
                   "coordination_run_id": self.claimed_reservation.replace("r", "c")} for name in names
        }}))

    def test_legacy_work_without_a_saved_name_uses_its_original_key(self) -> None:
        directory = phase_reservation.phase_directory(self.session_dir, "3")
        _ = phase_reservation.enroll(directory, "3", "board_ready")
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.repo) + "\n")
        _ = (directory / phase_reservation.BASELINE_FILE).write_text(self.head + "\n")
        current = work_name.legacy_work_name("fixture-session", "3")
        original = work_name.legacy_work_name("former-session", "3")
        for state, expected in ((phase_reservation.AWAITING_FIRST_TOUCH, current),
                                (phase_reservation.ACTIVE, original), (phase_reservation.PENDING, original)):
            with self.subTest(state=state):
                if state == phase_reservation.ACTIVE:
                    self.map_reservation(original)
                if state == phase_reservation.PENDING:
                    phase_reservation.committed(directory, self.head)
                self.assertEqual(phase_reservation.read_state(directory)["kind"], state)
                with mock.patch.dict(os.environ, {work_name.SESSION_ENVIRONMENT: current}):
                    self.assertEqual(self.decide(self.payload(), claude=True), 0)
                self.assertEqual(self.calls[-1], (["check", "--path", "file:example.txt", "--json"], expected, None))
                self.assertFalse((directory / work_name.WORK_NAME_FILE).exists())

    def test_a_pending_legacy_phase_uses_the_bare_session_among_aliases(self) -> None:
        directory = phase_reservation.phase_directory(self.session_dir, "37")
        _ = phase_reservation.enroll(directory, "37", "board_ready")
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.repo) + "\n")
        _ = phase_reservation.record_active(directory, phase_reservation.Acquisition("r1", "c1", self.head))
        phase_reservation.committed(directory, self.head)
        base = self.record.rows[0].current_session
        former = ("former-session", work_name.legacy_work_name("former-session", "37"))
        self.map_reservation(*former, base)
        args = ["release", "--session-dir", str(self.session_dir), "--repo", str(self.repo),
                "--phase", "37", "--reservation", "r1"]
        with mock.patch.object(staff, "caller_identity", return_value=base):
            self.assertEqual(phase_reservation.main(args), 0)
        self.assertEqual(self.calls, [(["release", "r1", "--json"], base, None)])
        self.map_reservation(*former)
        self.assertEqual(phase_reservation.read_phase_work_name(directory, base), former[1])
        self.map_reservation(former[1], work_name.legacy_work_name("other-session", "37"))
        with self.assertRaisesRegex(phase_reservation.StateRefused, "several keys name reservation r1"):
            _ = phase_reservation.read_phase_work_name(directory, base)

    def test_a_claude_worker_checks_open_legacy_work_under_the_directors_name(self) -> None:
        unit = self.record.rows[0]
        worker = staff.StaffRow(staff.StaffId("worker"), "worker", "impl", staff.ReportsTo(unit.id),
                                current_session=staff.StaffId("claude-worker"))
        directory = phase_reservation.phase_directory(self.session_dir, "108")
        _ = phase_reservation.enroll(directory, "108", "board_ready")
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.repo) + "\n")
        key = work_name.legacy_work_name(unit.current_session, "108")
        with (mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((unit, worker))),
              mock.patch.dict(os.environ, {"UNIT_RUN_DIR": str(self.session_dir),
                                           phase_reservation.BOUND_PHASE_ENVIRONMENT: "0",
                                           work_name.SESSION_ENVIRONMENT: key})):
            self.assertEqual(self.decide(self.payload(worker.current_session), claude=True), 0)
        self.assertEqual(self.calls, [(["check", "--path", "file:example.txt", "--json"], key, None)])
        self.assertFalse((directory / work_name.WORK_NAME_FILE).exists())

    def test_the_first_edit_after_enroll_saves_a_new_name_and_claims_the_production_target(self) -> None:
        directory = phase_reservation.phase_directory(self.session_dir, "8")
        _ = phase_reservation.enroll(directory, "8", "board_ready")
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.repo) + "\n")
        _ = (directory / phase_reservation.BASELINE_FILE).write_text(self.head + "\n")
        document = self.repo / "production.md"
        _ = document.write_text("# Production fixture\n")
        production = staff.StaffRow(staff.StaffId("production"), "showrunner", "production", staff.StaffRoot(),
                                    current_session=staff.StaffId("production-session"),
                                    doc=staff.LiveDoc("natedev", document))
        unit = replace(self.record.rows[0], parent=staff.ReportsTo(production.id))
        record = staff.StaffSnapshot((unit, production))
        with (mock.patch.object(staff, "local_snapshot", return_value=record),
              mock.patch.object(staff, "snapshot", return_value=record),
              mock.patch.dict(os.environ, {work_name.SESSION_ENVIRONMENT: "",
                                           phase_reservation.BOUND_PHASE_ENVIRONMENT: "0"})):
            self.assertEqual(self.decide(self.payload(), claude=True), 0)
        key = work_name.read_work_name(directory)
        self.assertTrue(work_name.has_start_time(key))
        self.assertEqual(self.calls, [
            (["claim", "--target", "main", "--head", self.head, "--path", "file:example.txt", "--json"], key, None),
            (["check", "--path", "file:example.txt", "--json"], key, None),
        ])

    def test_the_checkpoint_recovers_the_legacy_key_when_the_saved_name_is_empty(self) -> None:
        directory = phase_reservation.phase_directory(self.session_dir, "9")
        _ = phase_reservation.enroll(directory, "9", "board_ready")
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.repo) + "\n")
        _ = (directory / work_name.WORK_NAME_FILE).write_text("\n")
        self.assertTrue(phase_reservation.record_active(directory, phase_reservation.Acquisition("r1", "c1", self.head)))
        legacy = work_name.legacy_work_name("former-session", "9")
        self.map_reservation(legacy)
        args = ["drift", "--session-dir", str(self.session_dir), "--repo", str(self.repo),
                "--phase", "9", "--reservation", "r1"]
        with mock.patch.object(staff, "caller_identity", return_value="fixture-session"):
            self.assertEqual(phase_reservation.main(args), 0)
        self.assertEqual(self.calls, [(["drift", "--full", "--reservation", "r1", "--json"], legacy, None)])

    def record_legacy_work(self, phase: str, name: str) -> Path:
        directory = phase_reservation.phase_directory(self.session_dir, phase)
        _ = phase_reservation.enroll(directory, phase, "board_ready")
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.repo) + "\n")
        if name:
            _ = (directory / work_name.WORK_NAME_FILE).write_text(name)
        self.assertTrue(phase_reservation.record_active(directory, phase_reservation.Acquisition("old", "old-run", self.head)))
        return directory

    def assert_adhoc_uses_legacy_group(self, directory: Path, session: str) -> None:
        answer = phase_reservation.check_adhoc_edit(self.session_dir, self.repo, ["example.txt"], "fixture-session",
                                                   owner=self.record.rows[0])
        self.assertEqual(answer.status, phase_reservation.CLEAR)
        phase = next(phase for phase in phase_reservation.open_phases(self.session_dir) if phase.directory != directory)
        key = work_name.legacy_work_name(session, phase.phase)
        self.assertEqual(work_name.read_work_name(phase.directory), key)
        self.assertEqual([(call[0][0], call[1]) for call in self.calls], [("claim", key), ("check", key)])

    def test_the_adhoc_start_uses_the_open_legacy_group_in_its_checkout(self) -> None:
        directory = self.record_legacy_work("37", work_name.legacy_work_name("former-session", "37"))
        self.assert_adhoc_uses_legacy_group(directory, "former-session")

    def test_the_adhoc_start_uses_a_saved_bare_session_key(self) -> None:
        directory = self.record_legacy_work("37", "former-session")
        phase_reservation.committed(directory, self.head, repo=self.repo)
        self.assert_adhoc_uses_legacy_group(directory, "former-session")

    def test_the_adhoc_start_uses_active_legacy_work_without_a_saved_name(self) -> None:
        directory = self.record_legacy_work("22", "")
        self.assert_adhoc_uses_legacy_group(directory, self.record.rows[0].current_session)

    def test_the_checkpoint_releases_adhoc_edits_and_removes_the_name_from_history(self) -> None:
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        phase, = phase_reservation.open_phases(self.session_dir)
        name = work_name.read_work_name(phase.directory)
        self.map_reservation(name)
        history_dir = self.folder / "staff.json-berth-work"
        history, = history_dir.glob("*.json")
        allocated = cast(list[str], json.loads(history.read_text()))
        self.assertEqual(allocated, [name])
        other = work_name.make_work_name("other work", datetime(2026, 12, 5, tzinfo=timezone.utc), ())
        _ = history.write_text(json.dumps([name, other]))
        _ = (self.repo / "unrelated.txt").write_text("Keep this edit.\n")
        args = ["release-adhoc-edit", "--session-dir", str(self.session_dir), "--repo", str(self.repo),
                "--commit", self.head]
        with mock.patch.object(staff, "caller_identity", return_value="fixture-session"):
            self.assertEqual(phase_reservation.main(args), 0)
            self.assertEqual(phase_reservation.main(args), 0)
        self.assertEqual([key for argv, key, _ in self.calls if argv[0] == "release"], [name])
        self.assertEqual(phase_reservation.open_phases(self.session_dir), [])
        self.assertFalse(phase.directory.exists())
        self.assertEqual(json.loads(history.read_text()), [other])

    def test_adhoc_release_retries_at_the_current_head(self) -> None:
        base = self.head
        self.head = commit_repository(self.repo, "Checkpoint", allow_empty=True)
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        phase, = phase_reservation.open_phases(self.session_dir)
        self.map_reservation(work_name.read_work_name(phase.directory))
        args = ["release-adhoc-edit", "--session-dir", str(self.session_dir), "--repo", str(self.repo), "--commit"]

        def refused(commit: str, reason: str) -> None:
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(phase_reservation.main([*args, commit]), 2)
            self.assertIn(reason, errors.getvalue())
            self.assertEqual(phase_reservation.read_state(phase.directory)["kind"], phase_reservation.PENDING)

        with mock.patch.object(staff, "caller_identity", return_value="fixture-session"):
            for failure, reason in (
                (('{"message":"target moved"}', ""), "target moved"),
                (("", "board unavailable"), "board unavailable"),
                (OSError("cannot start cargo-berth"), "cannot start cargo-berth"),
                (subprocess.TimeoutExpired("cargo-berth", 1), "timed out"),
            ):
                with self.subTest(reason=reason):
                    self.release_failure = failure
                    refused(self.head, reason)
            self.fail_all_calls = True
            for failure, reason in (
                (OSError("cargo-berth missing"), "cargo-berth missing"),
                (subprocess.TimeoutExpired("cargo-berth", 1), "timed out"),
            ):
                with self.subTest(all_calls=reason):
                    self.release_failure = failure
                    refused(self.head, reason)
            self.fail_all_calls = False
            self.fail_after_release = True
            with self.subTest(reason="release and board"):
                self.release_failure = ("", "release refused")
                refused(self.head, "release refused")
            self.release_failure = None
            self.board_status = ""
            with self.subTest(reason="board after release"):
                refused(self.head, "cannot confirm on board")
            self.fail_after_release = False
            self.board_status = ""
            self.protected_tip = ""
            pending = (phase.directory / phase_reservation.STATE_FILE).read_bytes()
            _ = subprocess.run(["git", "-C", str(self.repo), "switch", "--detach", base], check=True, capture_output=True)
            sibling = commit_repository(self.repo, "Other work", allow_empty=True)
            with self.subTest(reason="unrelated commit"):
                refused(sibling, "does not contain")
                self.assertEqual((phase.directory / phase_reservation.STATE_FILE).read_bytes(), pending)
            _ = subprocess.run(["git", "-C", str(self.repo), "switch", "main"], check=True, capture_output=True)
            current = commit_repository(self.repo, "More work", allow_empty=True)
            with self.subTest(reason="old commit"):
                refused(self.head, f"HEAD {current}")
            with self.subTest(reason="retry"):
                self.assertEqual(phase_reservation.main([*args, current]), 0)
                self.assertEqual(self.protected_tip, current)
                self.assertFalse(phase.directory.exists())

    def release_adhoc(self) -> int:
        with mock.patch.object(staff, "caller_identity", return_value="fixture-session"):
            return phase_reservation.main(["release-adhoc-edit", "--session-dir", str(self.session_dir),
                                           "--repo", str(self.repo), "--commit", self.head])

    def test_the_checkpoint_lists_active_reservations_of_this_session_in_this_checkout(self) -> None:
        ledger = self.repo / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir()
        claims = [("r2", "fixture-session"), ("r3", "other-session")]
        _ = (ledger / phase_reservation.JOURNAL_FILE).write_text("".join(
            json.dumps({"op": "claim", "reservation_id": key, "resolved_session": {"session_id": session}}) + "\n"
            for key, session in claims))
        held = berth_board.Reservation("r2", "main", self.repo, "topic", ("file:a.txt", "tree:src"), "active", "blocking")
        board = berth_board.Board((held, replace(held, reservation_id="r3"),
                                   replace(held, reservation_id="r4", holder_worktree_root=self.folder / "other"),
                                   replace(held, reservation_id="r5", lifecycle="outstanding")))
        line = ("reservation r2 stays active: a.txt, src/. If its work is complete, run "
                f"`cd {shlex.quote(str(self.repo))} && cargo-berth release r2`.")
        with mock.patch.object(berth_board, "read_board", return_value=board), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.release_adhoc(), 0)
        self.assertEqual(output.getvalue().splitlines(), [line])
        self.assertNotIn("release", [argv[0] for argv, _, _ in self.calls])

        _ = self.start_adhoc_edit()
        missing = replace(held, reservation_id="r6")
        with (mock.patch.object(berth_board, "read_board", return_value=berth_board.Board((held, missing))),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(self.release_adhoc(), 0)
        self.assertEqual(output.getvalue().splitlines(), [
            "ended the record of ad hoc reservation r1", line,
            "reservation r6 stays active: a.txt, src/ (its session is not known). If its work is complete, run "
            + f"`cd {shlex.quote(str(self.repo))} && cargo-berth release r6`."])
        self.assertEqual([argv[1] for argv, _, _ in self.calls if argv[0] == "release"], ["r1"])

    def test_the_checkpoint_reports_an_unreadable_board_without_a_record(self) -> None:
        self.board_status = "unavailable"
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(self.release_adhoc(), 0)
        text = f"Cannot read which reservations stay active in {self.repo}: "
        self.assertEqual(errors.getvalue(), text + "cannot confirm on board\n")

        ledger = self.repo / ".git" / phase_reservation.LEDGER_DIRECTORY
        ledger.mkdir()
        _ = (ledger / phase_reservation.JOURNAL_FILE).write_text("[" * 200_000)
        held = berth_board.Reservation("r2", "main", self.repo, "topic", ("file:a.txt",), "active", "blocking")
        for damage, entry in (("folder", replace(held, holder_worktree_root=Path("/wrong\0folder"))), ("journal", held)):
            with (self.subTest(damage=damage), redirect_stderr(io.StringIO()) as errors,
                  mock.patch.object(berth_board, "read_board", return_value=berth_board.Board((entry,)))):
                self.assertEqual(self.release_adhoc(), 0)
                self.assertTrue(errors.getvalue().startswith(text), errors.getvalue())

    def start_adhoc_edit(self) -> phase_reservation.OpenPhase:
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        phase, = phase_reservation.open_phases(self.session_dir)
        self.map_reservation(work_name.read_work_name(phase.directory))
        return phase

    def assert_the_record_names_the_second_claim(self, files: str = "example.txt\n") -> None:
        phase, = phase_reservation.open_phases(self.session_dir)
        self.assertEqual(phase_reservation.read_state(phase.directory)["kind"], phase_reservation.ACTIVE)
        self.assertEqual(phase_reservation.recorded_reservation(phase.directory), "r2")
        self.assertEqual((phase.directory / phase_reservation.FILES_FILE).read_text(), files)

    def test_a_release_between_the_read_and_the_lock_keeps_the_new_claim(self) -> None:
        # List 6343: the release removes the record after the edit hook reads the open work.
        for reader in ("enrolled_phases", "missing_record_phases"):
            with self.subTest(after=reader):
                self.protected_tip = ""
                self.claimed_reservation = "r1"
                _ = self.start_adhoc_edit()
                read = cast(Callable[..., object], getattr(phase_reservation, reader))

                def release_after_the_read(*arguments: object, read: Callable[..., object] = read) -> object:
                    answer = read(*arguments)
                    self.assertEqual(self.release_adhoc(), 0)
                    self.assertEqual(phase_reservation.open_phases(self.session_dir), [])
                    self.map_reservation()
                    self.claimed_reservation = "r2"
                    return answer

                with (mock.patch.object(phase_reservation, "home_worktree", return_value=self.repo),
                      mock.patch.object(phase_reservation, reader, side_effect=release_after_the_read) as window):
                    self.assertEqual(self.decide(self.payload(), claude=True), 0)
                window.assert_called_once()
                self.assert_the_record_names_the_second_claim()
                shutil.rmtree(self.session_dir / phase_reservation.PHASES_DIR)

    def leave_the_release_unconfirmed(self) -> phase_reservation.OpenPhase:
        phase = self.start_adhoc_edit()
        self.fail_after_release = True
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(self.release_adhoc(), 2)
        self.assertIn("cannot confirm on board", errors.getvalue())
        self.assertEqual(phase_reservation.read_state(phase.directory)["kind"], phase_reservation.PENDING)
        self.map_reservation()
        self.claimed_reservation = "r2"
        return phase

    def test_an_edit_after_an_unconfirmed_release_keeps_the_new_claim(self) -> None:
        # List 6343: Berth released r1, but the board read that confirms it failed.
        other = commit_repository(self.repo, "Other work", allow_empty=True)
        _ = subprocess.run(["git", "-C", str(self.repo), "reset", "--hard", self.head], check=True, capture_output=True)
        for status, tip in (("outstanding", self.head), ("outstanding", other), (phase_reservation.UNKNOWN_RESERVATION, ""),
                            *((status, "") for status in sorted(phase_reservation.RELEASED_LIFECYCLES))):
            with self.subTest(status=status, tip=tip):
                self.board_status = self.protected_tip = ""
                self.claimed_reservation = "r1"
                _ = self.leave_the_release_unconfirmed()
                self.board_status, self.protected_tip = status, tip
                self.assertEqual(self.decide(self.payload(), claude=True), 0)
                self.assert_the_record_names_the_second_claim()
                shutil.rmtree(self.session_dir / phase_reservation.PHASES_DIR)

    def test_an_adhoc_check_finishes_a_pending_release(self) -> None:
        _ = self.leave_the_release_unconfirmed()
        self.board_status = ""
        answer = phase_reservation.check_adhoc_edit(self.session_dir, self.repo, ["example.txt"], "fixture-session",
                                                    owner=self.record.rows[0])
        self.assertEqual(answer.status, phase_reservation.CLEAR)
        self.assert_the_record_names_the_second_claim()

    def test_the_new_claim_keeps_the_files_of_the_released_claim(self) -> None:
        other = self.repo / "other.txt"
        self.assertEqual(self.decide(self.payload(path=other), claude=True), 0)
        _ = self.leave_the_release_unconfirmed()
        self.board_status = ""
        _ = other.write_text("Later work.\n")
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        self.assert_the_record_names_the_second_claim("other.txt\nexample.txt\n")
        phase, = phase_reservation.open_phases(self.session_dir)
        self.map_reservation(work_name.read_work_name(phase.directory))
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(self.release_adhoc(), 0)
        self.assertIn("uncommitted changes: 'other.txt'", errors.getvalue())
        self.assert_the_record_names_the_second_claim("other.txt\nexample.txt\n")

    def test_a_refused_new_claim_keeps_the_changed_files_of_the_released_claim(self) -> None:
        other = self.repo / "other.txt"
        self.assertEqual(self.decide(self.payload(path=other), claude=True), 0)
        phase = self.leave_the_release_unconfirmed()
        self.board_status = ""
        _ = other.write_text("Later work.\n")
        blocked = phase_reservation.CheckAnswer("blocked_by_overlap", "held elsewhere", None)
        with mock.patch.object(phase_reservation, "_run_claim", return_value=(blocked, {})):
            self.assertIn("held elsewhere", self.refusal(self.payload()))
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(self.release_adhoc(), 0)
        self.assertIn("uncommitted changes: 'other.txt'", errors.getvalue())
        self.assertEqual((phase.directory / phase_reservation.FILES_FILE).read_text(), "other.txt\nexample.txt\n")
        other.unlink()
        self.assertEqual(self.release_adhoc(), 0)
        self.assertFalse(phase.directory.exists())

    def test_the_next_edit_records_a_claim_that_the_pending_record_does_not_name(self) -> None:
        # List 6343: a direct release ends r1 between the board read and the check.
        phase = self.start_adhoc_edit()
        name = work_name.read_work_name(phase.directory)
        phase_reservation.committed(phase.directory, self.head)
        self.claimed_reservation = "r2"
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        self.assertEqual(phase_reservation.read_state(phase.directory)["kind"], phase_reservation.PENDING)
        self.map_reservation(name)
        self.protected_tip = self.head
        self.calls.clear()
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        self.assert_the_record_names_the_second_claim()
        self.assertEqual(work_name.read_work_name(phase.directory), name)
        self.assertEqual([(argv[0], key) for argv, key, _ in self.calls if argv[0] != "board"], [("check", name)])

    def test_an_edit_keeps_a_pending_release_that_berth_does_not_prove(self) -> None:
        phase = self.leave_the_release_unconfirmed()
        pending = phase_reservation.read_state(phase.directory)
        with self.subTest(status="unavailable"):
            self.calls.clear()
            self.assertIn("cannot confirm on board", self.refusal(self.payload()))
            self.assertEqual([call[0][0] for call in self.calls], ["board"])
            self.assertEqual(phase_reservation.read_state(phase.directory), pending)
        with self.subTest(status="the second reservation is unavailable"):
            self.board_status = ""
            self.second_board_fails = True
            self.map_reservation(work_name.read_work_name(phase.directory))
            self.calls.clear()
            self.assertIn("cannot read r2", self.refusal(self.payload()))
            self.assertEqual([call[0][0] for call in self.calls], ["board", "board"])
            self.assertEqual(phase_reservation.read_state(phase.directory), pending)
        with self.subTest(status="ledger unreadable"):
            self.board_status = phase_reservation.LEDGER_UNREADABLE
            self.calls.clear()
            self.assertEqual(self.decide(self.payload(), claude=True), 0)
            self.assertEqual([call[0][0] for call in self.calls], ["board"])
            self.assertEqual(phase_reservation.read_state(phase.directory), pending)

    def test_an_edit_continues_a_pending_reservation_that_is_still_active(self) -> None:
        phase = self.start_adhoc_edit()
        phase_reservation.committed(phase.directory, self.head)
        pending = phase_reservation.read_state(phase.directory)
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        self.assertEqual(phase_reservation.read_state(phase.directory), pending)
        self.assertNotIn("release", [argv[0] for argv, _, _ in self.calls])

    def test_a_reservation_that_berth_released_ends_the_adhoc_record(self) -> None:
        args = ["release-adhoc-edit", "--session-dir", str(self.session_dir), "--repo", str(self.repo),
                "--commit", self.head]
        for status in (phase_reservation.RELEASED_WITHOUT_CHECKPOINT, *sorted(phase_reservation.CHECKPOINT_RELEASED)):
            with self.subTest(status=status):
                self.board_status = ""
                self.assertEqual(self.decide(self.payload(), claude=True), 0)
                phase, = phase_reservation.open_phases(self.session_dir)
                self.map_reservation()
                self.board_status = status
                with mock.patch.object(staff, "caller_identity", return_value="fixture-session"):
                    self.assertEqual(phase_reservation.main(args), 0)
                self.assertEqual(phase_reservation.open_phases(self.session_dir), [])
                self.assertFalse(phase.directory.exists())
        base = self.head
        for kind in (phase_reservation.ACTIVE, phase_reservation.PENDING):
            with self.subTest(kind=kind):
                self.board_status = ""
                self.head = commit_repository(self.repo, kind, allow_empty=True)
                self.assertEqual(self.decide(self.payload(), claude=True), 0)
                phase, = phase_reservation.open_phases(self.session_dir)
                if kind == phase_reservation.PENDING:
                    phase_reservation.committed(phase.directory, self.head)
                self.map_reservation()
                self.board_status = "released_after_checkpoint"
                self.protected_tip = self.head
                _ = subprocess.run(["git", "-C", str(self.repo), "switch", "--detach", base],
                                   check=True, capture_output=True)
                args[-1] = self.head if kind == phase_reservation.ACTIVE else base
                with mock.patch.object(staff, "caller_identity", return_value="fixture-session"):
                    self.assertEqual(phase_reservation.main(args), 0)
                self.assertFalse(phase.directory.exists())
                self.protected_tip = ""
        self.assertNotIn("release", [argv[0] for argv, _, _ in self.calls])

    def test_an_outstanding_commit_in_the_branch_ends_the_adhoc_record(self) -> None:
        # List 6330: a phase checkpoint released the reservation, and Berth removed the session mapping.
        for kind in (phase_reservation.ACTIVE, phase_reservation.PENDING):
            with self.subTest(kind=kind):
                self.board_status = self.protected_tip = ""
                self.claimed_reservation = "r1"
                self.assertEqual(self.decide(self.payload(), claude=True), 0)
                phase, = phase_reservation.open_phases(self.session_dir)
                _ = (self.repo / "example.txt").write_text(kind)
                self.protected_tip = commit_repository(self.repo, kind)
                self.head = commit_repository(self.repo, "Later work", allow_empty=True)
                if kind == phase_reservation.PENDING:
                    phase_reservation.committed(phase.directory, self.head)
                args = ["release-adhoc-edit", "--session-dir", str(self.session_dir), "--repo", str(self.repo),
                        "--commit", self.head]
                with mock.patch.object(staff, "caller_identity", return_value="fixture-session"):
                    self.assertEqual(phase_reservation.main(args), 0)
                self.assertEqual(phase_reservation.open_phases(self.session_dir), [])
                self.assertFalse(phase.directory.exists())
                # Berth gives the next edit of the same file a new claim while r1 stays outstanding.
                self.assertNotIn("release", [argv[0] for argv, _, _ in self.calls])
                self.claimed_reservation = "r2"
                self.calls.clear()
                answer = phase_reservation.check_adhoc_edit(self.session_dir, self.repo, ["example.txt"], "fixture-session",
                                                            owner=self.record.rows[0])
                self.assertEqual(answer.status, phase_reservation.CLEAR)
                self.assert_the_record_names_the_second_claim()
                active = cast(dict[str, object], phase_reservation.read_state(phase.directory)["active_phase_reservation"])
                self.assertEqual(active["coordination_run_id"], "c2")
                self.assertEqual([argv[0] for argv, _, _ in self.calls], ["claim", "check"])
                self.assertNotIn("r1", [argument for argv, _, _ in self.calls for argument in argv])
                self.assertEqual(phase_reservation.lifecycle(self.repo, "r1"), "outstanding")
                shutil.rmtree(self.session_dir / phase_reservation.PHASES_DIR)

    def test_an_outstanding_reservation_without_full_proof_keeps_the_adhoc_record(self) -> None:
        other = commit_repository(self.repo, "Other work", allow_empty=True)
        _ = subprocess.run(["git", "-C", str(self.repo), "reset", "--hard", self.head], check=True, capture_output=True)
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        phase, = phase_reservation.open_phases(self.session_dir)
        example = self.repo / "example.txt"
        _ = example.write_text("Committed work.\n")
        self.head = commit_repository(self.repo, "Checkpoint")
        self.board_status = "outstanding"
        args = ["release-adhoc-edit", "--session-dir", str(self.session_dir), "--repo", str(self.repo),
                "--commit", self.head]
        for kind in (phase_reservation.ACTIVE, phase_reservation.PENDING):
            if kind == phase_reservation.PENDING:
                phase_reservation.committed(phase.directory, self.head)
            for case, tip, text, code, reason in (
                ("no commit", "", "Committed work.\n", 2, "Berth has no commit for reservation r1"),
                ("commit not in the branch", other, "Committed work.\n", 2,
                 f"Berth protects {other}, which HEAD does not contain"),
                ("uncommitted change", self.head, "More work.\n", 0, "uncommitted changes: 'example.txt'"),
            ):
                with self.subTest(kind=kind, case=case):
                    self.protected_tip = tip
                    _ = example.write_text(text)
                    with (mock.patch.object(staff, "caller_identity", return_value="fixture-session"),
                          redirect_stderr(io.StringIO()) as errors):
                        self.assertEqual(phase_reservation.main(args), code)
                    self.assertIn(reason, errors.getvalue())
                    self.assertEqual(phase_reservation.read_state(phase.directory)["kind"], kind)
        self.assertNotIn("release", [argv[0] for argv, _, _ in self.calls])

    def test_a_later_commit_of_an_adhoc_file_keeps_the_adhoc_record(self) -> None:
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        phase, = phase_reservation.open_phases(self.session_dir)
        example = self.repo / "example.txt"
        _ = example.write_text("Protected work.\n")
        self.protected_tip = commit_repository(self.repo, "Checkpoint")
        _ = subprocess.run(["git", "-C", str(self.repo), "switch", "-qc", "side"], check=True, capture_output=True)
        _ = example.write_text("Work of another branch.\n")
        side = commit_repository(self.repo, "Other work")
        _ = subprocess.run(["git", "-C", str(self.repo), "switch", "-q", "main"], check=True, capture_output=True)
        _ = subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                            "merge", "--no-ff", "-qm", "Merge", "side"], check=True, capture_output=True)
        merged = phase_reservation.commit_id(self.repo, "HEAD")
        _ = example.write_text("Later work.\n")
        later = commit_repository(self.repo, "Later work")
        args = ["release-adhoc-edit", "--session-dir", str(self.session_dir), "--repo", str(self.repo), "--commit"]
        with mock.patch.object(staff, "caller_identity", return_value="fixture-session"):
            for kind in (phase_reservation.ACTIVE, phase_reservation.PENDING):
                with self.subTest(kind=kind):
                    if kind == phase_reservation.PENDING:
                        phase_reservation.committed(phase.directory, merged)
                    with redirect_stderr(io.StringIO()) as errors:
                        self.assertEqual(phase_reservation.main([*args, later]), 0)
                    self.assertIn(f"change the ad hoc files: {later}. "
                                  + f"Run `cd {shlex.quote(str(self.repo))} && cargo-berth release r1`", errors.getvalue())
                    self.assertNotIn(side, errors.getvalue())
                    self.assertEqual(phase_reservation.read_state(phase.directory)["kind"], kind)
            _ = subprocess.run(["git", "-C", str(self.repo), "reset", "--hard", merged], check=True, capture_output=True)
            with self.subTest(case="merged work does not count"):
                self.assertEqual(phase_reservation.main([*args, merged]), 0)
                self.assertFalse(phase.directory.exists())
        self.assertNotIn("release", [argv[0] for argv, _, _ in self.calls])

    def test_a_checkpoint_in_another_checkout_keeps_the_invoking_checkouts_adhoc_record(self) -> None:
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        phase, = phase_reservation.open_phases(self.session_dir)
        other = self.folder / "checkpoint"
        _ = subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-qb", "checkpoint", str(other)],
                           capture_output=True, check=True)
        _ = subprocess.run(["git", "-C", str(other), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                            "commit", "--allow-empty", "-qm", "Checkpoint"], check=True, capture_output=True)
        args = ["release-adhoc-edit", "--session-dir", str(self.session_dir), "--repo", str(other),
                "--commit", phase_reservation.commit_id(other, "HEAD")]
        with chdir(self.repo):
            self.assertEqual(phase_reservation.main(args), 0)
        self.assertEqual(phase_reservation.read_state(phase.directory)["kind"], phase_reservation.ACTIVE)
        self.assertEqual([argv[0] for argv, _, _ in self.calls], ["claim", "check", "board"])
        self.assertEqual(self.calls[-1][0], ["board", "--json"])

    def test_uncommitted_adhoc_files_keep_the_reservation(self) -> None:
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        phase, = phase_reservation.open_phases(self.session_dir)
        self.map_reservation(work_name.read_work_name(phase.directory))
        _ = (self.repo / "example.txt").write_text("Keep this work.\n")
        args = ["release-adhoc-edit", "--session-dir", str(self.session_dir), "--repo", str(self.repo),
                "--commit", self.head]
        for kind in (phase_reservation.ACTIVE, phase_reservation.PENDING):
            with self.subTest(kind=kind):
                if kind == phase_reservation.PENDING:
                    phase_reservation.committed(phase.directory, self.head)
                    _ = subprocess.run(["git", "-C", str(self.repo), "add", "example.txt"], check=True)
                with (mock.patch.object(staff, "caller_identity", return_value="fixture-session"),
                      redirect_stderr(io.StringIO()) as errors):
                    self.assertEqual(phase_reservation.main(args), 0)
                self.assertIn("ad hoc files have uncommitted changes: 'example.txt'", errors.getvalue())
                self.assertEqual(phase_reservation.read_state(phase.directory)["kind"], kind)
        self.assertNotIn("release", [argv[0] for argv, _, _ in self.calls])

    def test_ignored_adhoc_files_allow_checkpoint_release(self) -> None:
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        phase, = phase_reservation.open_phases(self.session_dir)
        name = work_name.read_work_name(phase.directory)
        self.map_reservation(name)
        _ = (self.repo / ".git" / "info" / "exclude").write_text("example.txt\n")
        _ = (self.repo / "example.txt").write_text("Ignored work.\n")
        args = ["release-adhoc-edit", "--session-dir", str(self.session_dir), "--repo", str(self.repo),
                "--commit", self.head]
        with mock.patch.object(staff, "caller_identity", return_value="fixture-session"):
            self.assertEqual(phase_reservation.main(args), 0)
        self.assertEqual([key for argv, key, _ in self.calls if argv[0] == "release"], [name])
        self.assertEqual(phase_reservation.open_phases(self.session_dir), [])

    def test_a_standalone_repository_uses_its_own_integration_target(self) -> None:
        other = self.folder / "production"
        _ = subprocess.run(["git", "init", "-qb", "production-integration", str(other)], check=True, capture_output=True)
        document = other / "production.md"
        _ = document.write_text("# Production fixture\n")
        production = staff.StaffRow(staff.StaffId("production"), "showrunner", "production", staff.StaffRoot(),
                                    current_session=staff.StaffId("production-session"), doc=staff.LiveDoc("natedev", document))
        unit = replace(self.record.rows[0], parent=staff.ReportsTo(production.id))
        record = staff.StaffSnapshot((unit, production))
        with (mock.patch.object(staff, "local_snapshot", return_value=record),
              mock.patch.object(staff, "snapshot", return_value=record)):
            self.assertEqual(self.decide(self.payload(), claude=True), 0)
        self.assertEqual(self.calls[0][0], ["claim", "--head", self.head, "--path", "file:example.txt", "--json"])

    def test_an_edit_in_a_nested_checkout_uses_that_checkouts_phase(self) -> None:
        nested = self.repo / "nested"
        _ = subprocess.run(["git", "init", "-qb", "nested", str(nested)], check=True, capture_output=True)
        names = [work_name.legacy_work_name("fixture-session", phase) for phase in ("1", "2")]
        for phase, root, name in zip(("1", "2"), (self.repo, nested), names, strict=True):
            directory = phase_reservation.phase_directory(self.session_dir, phase)
            _ = phase_reservation.enroll(directory, phase, "board_ready")
            _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(root) + "\n")
            _ = (directory / work_name.WORK_NAME_FILE).write_text(name)
        self.assertEqual(self.decide(self.payload(path=nested / "new.txt"), claude=True), 0)
        self.assertEqual(self.calls, [(["check", "--path", "file:new.txt", "--json"], names[1], None)])

    def test_a_bound_director_starts_named_adhoc_work(self) -> None:
        native = staff.native_id("00000000-0000-4000-8000-000000000010")
        owner = replace(self.record.rows[0], kind="test_unit", name="i1716-fixture", current_session=native,
                        ownership=staff.RecordedOwnership(2, "claude", "natedev"))
        record = staff.StaffSnapshot(rows=(owner,))
        paths = self.session_dir / phase_reservation.PHASE_BINDINGS
        paths.mkdir()
        _ = (paths / f"{native}.2.json").write_text(json.dumps({
            "member": owner.id, "native_session": owner.current_session, "generation": 2,
            "work": {"run": str(self.session_dir), "home": str(self.repo), "base_key": "old-session", "phases": {}},
        }))
        with (mock.patch.object(staff, "local_snapshot", return_value=record),
              mock.patch.dict(os.environ, {phase_reservation.BOUND_PHASE_ENVIRONMENT: "1"})):
            self.assertEqual(self.decide(self.payload(native), claude=True), 0)
        phase, = phase_reservation.open_phases(self.session_dir)
        name = work_name.read_work_name(phase.directory)
        self.assertTrue(work_name.has_start_time(name))
        self.assertEqual(phase_reservation.read_state(phase.directory)["kind"], phase_reservation.ACTIVE)
        self.assertEqual([call[0][0] for call in self.calls], ["claim", "check"])
        self.assertEqual([call[1] for call in self.calls], [name, name])

    def test_relative_claude_edit_checks_the_bound_phase_from_the_payload_cwd(self) -> None:
        native = staff.native_id("00000000-0000-4000-8000-000000000011")
        owner = replace(self.record.rows[0], kind="test_unit", name="i1716-fixture", current_session=native,
                        ownership=staff.RecordedOwnership(2, "claude", "natedev"))
        directory = phase_reservation.phase_directory(self.session_dir, "3")
        _ = phase_reservation.enroll(directory, "3", "board_ready")
        name = work_name.legacy_work_name("former-session", "3")
        _ = (directory / work_name.WORK_NAME_FILE).write_text(name)
        bindings = self.session_dir / phase_reservation.PHASE_BINDINGS
        bindings.mkdir()
        _ = (bindings / f"{native}.2.json").write_text(json.dumps({
            "member": owner.id, "native_session": native, "generation": 2,
            "work": {"run": str(self.session_dir), "home": str(self.repo), "base_key": "former-session",
                     "phases": {"instance-3": {"directory": "3", "key": name}}},
        }))
        subfolder = self.repo / "subfolder"
        subfolder.mkdir()
        with (mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((owner,))),
              mock.patch.dict(os.environ, {phase_reservation.BOUND_PHASE_ENVIRONMENT: "1"})):
            self.assertEqual(self.decide(self.payload(native, cwd=subfolder, path=Path("new.txt")), claude=True), 0)
        self.assertEqual(self.calls, [(["check", "subfolder/new.txt", "--json"], name, None)])

    def test_claude_worker_uses_its_dispatch_run_after_the_director_changes_runs(self) -> None:
        owner = self.record.rows[0]
        worker = staff.StaffRow(staff.StaffId("worker"), "worker", "impl", staff.ReportsTo(owner.id),
                                current_session=staff.StaffId("worker-session"))
        earlier = self.folder / "dispatch-run"
        names = [work_name.legacy_work_name(session, "7") for session in ("dispatch-session", "current-session")]
        for run, name in zip((earlier, self.session_dir), names, strict=True):
            directory = phase_reservation.phase_directory(run, "7")
            _ = phase_reservation.enroll(directory, "7", "board_ready")
            _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.repo) + "\n")
            _ = (directory / work_name.WORK_NAME_FILE).write_text(name)
        with (mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((owner, worker))),
              mock.patch.dict(os.environ, {"UNIT_RUN_DIR": str(earlier), "CLAUDE_CODE_SESSION_ID": "worker-session"})):
            self.assertEqual(self.decide(self.payload("worker-session"), claude=True), 0)
        self.assertEqual(self.calls, [(["check", "--path", "file:example.txt", "--json"], names[0], None)])

    def test_unbound_codex_unit_starts_named_adhoc_work(self) -> None:
        payload = json.dumps({"session_id": "fixture-session", "cwd": str(self.repo), "tool_name": "apply_patch",
                              "tool_input": {"command": "*** Add File: example.txt\n+example\n"}})
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture-session", "UNIT_RUN_DIR": str(self.session_dir),
                                         phase_reservation.BOUND_PHASE_ENVIRONMENT: "0"}):
            self.assertEqual(self.decide(payload, claude=False), 0)
        phase, = phase_reservation.open_phases(self.session_dir)
        key = work_name.read_work_name(phase.directory)
        self.assertTrue(work_name.has_start_time(key))
        self.assertEqual([(call[0][0], call[1]) for call in self.calls], [("claim", key), ("check", key)])

    def test_open_legacy_work_uses_its_saved_name(self) -> None:
        directory = phase_reservation.phase_directory(self.session_dir, "3")
        _ = phase_reservation.enroll(directory, "3", "board_ready")
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(self.repo) + "\n")
        name = work_name.legacy_work_name("former-session", "3")
        _ = (directory / work_name.WORK_NAME_FILE).write_text(name)
        self.assertEqual(self.decide(self.payload(), claude=True), 0)
        self.assertEqual(self.calls, [(["check", "--path", "file:example.txt", "--json"], name, None)])

"""Exercise terminal relaunches using short-lived Python children and temporary state."""

from __future__ import annotations

from scripts.lib.process_supervisor import ManagedProcess, launch as launch_process

import json
import os
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from typing import TypedDict, cast, override
import unittest
from unittest.mock import patch


# Hang guards allow for load 136 on natedev (2026-10-29).

from scripts.lib.process_group import send_process_group
from scripts.lib.sigint_test_support import with_default_sigint
from scripts.accounts import accounts
from scripts.agents.test_support import ShutdownTestCase
from scripts.lib import relaunch, session_folder
from scripts.lib.state_home_test_support import isolate_state_home
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import staff, worker
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id
from scripts.lib.resume_message import AccountMove, ResumeWorkers, resume_message
from scripts.herdr.missing_binary import MISSING_HERDR_BIN
from scripts.worktree import worktree_records

SUPERVISOR = Path(__file__).with_name("relaunch.py")


def setUpModule() -> None:
    isolate_state_home()


class RelaunchObservation(TypedDict):
    parent: int
    process_group: int
    cwd: str
    marker: str
    removed: bool


class FinishedChild:
    def wait(self) -> int:
        return 23


class UnitResumeCommandTests(StaffTestCase):
    def test_standalone_resume_keeps_the_command_when_staff_is_unreadable(self) -> None:
        from scripts.agents import code_mode, pane_record

        identity = fixture_runtime_id("standalone-with-unreadable-staff")
        arguments = ["claude", "--resume", identity, "--remote-control", "fixture", "--", "Continue."]
        staff_file = self.root / "unreadable-staff.json"
        _ = staff_file.write_text("{\n")
        with (patch.dict(os.environ, {"STAFF_FILE": str(staff_file), "RELAUNCH_AGENT_TOOL": "claude",
                                      "HERDR_ENV": "", "RELAUNCH_PROMPT_DELIVERY": ""}),
              patch.object(pane_record, "RECORD_DIR", self.root / "unrecorded-panes"),
              patch.object(code_mode, "transcript_mode", side_effect=AssertionError("parsed an unrecorded resume")),
              patch.object(relaunch, "resolve_program", return_value="/fixture/claude"),
              patch.object(subprocess, "Popen", return_value=FinishedChild()) as child):
            self.assertEqual(relaunch.main(["run", "--", *arguments]), 23)
        gate = Path(accounts.__file__).resolve()
        self.assertEqual(child.call_args.args[0], [sys.executable, str(gate), "exec-prepared", "claude",
                                                  "/fixture/claude", *arguments[1:]])
        self.assertNotIn(code_mode.CODE_MODE_ENV, cast(dict[str, str], child.call_args.kwargs["env"]))

    def test_terminal_relaunch_preserves_or_replaces_the_director_conversation(self) -> None:
        self.check_terminal_director_relaunch()

    def test_terminal_continue_uses_the_directors_current_conversation(self) -> None:
        self.check_terminal_director_relaunch(current_selection="-c")

    def test_terminal_bare_resume_keeps_the_native_picker(self) -> None:
        from scripts.agents import code_mode

        row = fixture_member("showrunner", name="runner")
        with (patch.dict(os.environ, {"STAFF_ID": row.id, "RELAUNCH_AGENT_TOOL": "claude",
                                      "RELAUNCH_PROMPT_DELIVERY": ""}),
              patch.object(relaunch, "resolve_program", return_value="/fixture/claude"),
              patch.object(code_mode, "director_commands") as commands,
              patch.object(subprocess, "Popen", return_value=FinishedChild()) as child):
            for flag in ("--resume", "-r"):
                with self.subTest(flag=flag):
                    self.assertEqual(relaunch.main(["run", "--", "claude", flag]), 23)
                    arguments = cast(list[str], child.call_args.args[0])
                    self.assertEqual(arguments[-1], flag)
                    self.assertNotIn(row.current_session, arguments)
        commands.assert_not_called()

    def test_relaunch_preserves_remote_control_from_a_saved_code_mode_launch(self) -> None:
        from scripts.agents import code_mode, pane_record
        from scripts.herdr import pane_launch

        identity = fixture_runtime_id("producer-code-mode-relaunch")
        row = fixture_member("producer", name="producer", runtime_id=identity)
        entry = pane_record.launch("w1:p1", identity, str(self.root), {code_mode.CODE_MODE_ENV: "1"},
                                  ["claude", "--remote-control", row.name])
        arguments = ["claude", "--resume", identity, "--remote-control", row.name, "--", "Continue."]
        with (patch.object(pane_record, "matching_launch", return_value=entry),
              patch.object(pane_launch, "native_kind", return_value="claude"),
              patch.object(code_mode, "transcript_mode", side_effect=AssertionError("parsed saved launch"))):
            actual, environment = relaunch.restored_launch(arguments, {"HERDR_ENV": "1"})
        self.assertEqual(actual, arguments)
        self.assertEqual(environment[code_mode.CODE_MODE_ENV], "1")

    def test_terminal_takeover_retry_refuses_different_launch_options(self) -> None:
        from scripts.agents import code_mode, remote, stop_resume
        from scripts.herdr import herdr
        from scripts.lib.test_models_registry import write_registry

        document = self.root / "production.md"
        _ = document.write_text("# Production\n")
        row = fixture_member("showrunner", name="runner", doc=staff.LiveDoc(remote.local_machine(), document))
        home = self.root / "director-account"
        registry = write_registry(self.root / "models.conf")
        replacement = fixture_runtime_id("terminal-pending-replacement")
        saved_options = ["--permission-mode", "default"]
        command = ["run", "--", "claude", "--resume", row.current_session]
        with (patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), "SHUTDOWN_STATE_DIR": str(self.root / "shutdown"),
                                     "RELAUNCH_AGENT_TOOL": "claude", "RELAUNCH_PROMPT_DELIVERY": ""}),
              patch.object(stop_resume, "resume", return_value=stop_resume.ClaudeUp(replacement, "w1:p1", "claude2")) as resume,
              patch.object(relaunch, "child_launch") as child, redirect_stderr(StringIO()) as errors):
            opening = stop_resume.code_mode_opening(row, staff.snapshot(), self.root, home,
                                                    code_mode.CodeModeSwitch(home / "source.jsonl"))
            opening = code_mode.record_takeover_launch(opening, row, self.root, saved_options)
            _ = opening.before_prompt(herdr.SessionTranscript(home, replacement))
            current = staff.by_id(row.id)
            assert current is not None
            pending = stop_resume.pending_director_opening(current)
            assert isinstance(pending, code_mode.PendingDirectorOpening)

            self.assertEqual(relaunch.main([*command, "--permission-mode", "plan", "--disallowedTools", "Edit,Write"]), 1)
            self.assertIn("launch options differ from the pending takeover", errors.getvalue())
            resume.assert_not_called()
            self.assertEqual(stop_resume.pending_director_opening(current), pending)
            self.assertEqual(relaunch.main([*command, *saved_options]), 0)
            resume.assert_called_once_with(row.id, keep_workers=True)
            child.assert_not_called()

    def check_terminal_director_relaunch(self, *, current_selection: str = "") -> None:
        from datetime import datetime, timezone

        from scripts.agents import code_mode, member_launch
        from scripts.herdr import herdr
        from scripts.lib.atomic_file import write_text_atomic
        from scripts.lib.test_models_registry import write_registry

        home = self.root / "director-account"
        projects = home / "projects" / "fixture"
        projects.mkdir(parents=True)
        write_text_atomic(home / ".claude.json", "{}\n")
        configured = member_launch.ConfiguredLaunch(accounts.numbered_account_label("claude2", "claude"),
            member_launch.ModelId("opus"), member_launch.Effort("high"), home)
        registry = self.root / "models.conf"
        _ = write_registry(registry, {"roles": {"showrunner.ordinary.code_mode": "true"}})
        replacement = fixture_runtime_id("terminal-code-mode-replacement")

        for name, pinned in (("ordinary", False), ("pinned", True)):
            with self.subTest(pinned=pinned):
                document = self.root / f"{name}.md"
                write_text_atomic(document, "# Production\n")
                row = fixture_member("showrunner", name=name, doc=staff.LiveDoc("natedev", document))
                row = staff.set_home(row.id, staff.SessionHome(home))
                transcript = projects / f"{row.current_session}.jsonl"
                write_text_atomic(transcript, json.dumps({"type": "repl-mode", "replMode": pinned}) + "\n")

                def start(_server: str, _destination: herdr.NewTab, prepared: herdr.PreparedAgentEnvironment,
                          _kind: str, arguments: list[str], opening: herdr.OpeningPrompt, _timeout: int,
                          **_options: object) -> herdr.AgentLaunched:
                    self.assertEqual(prepared.env[code_mode.CODE_MODE_ENV], "1")
                    self.assertEqual(prepared.env["CLAUDE_CONFIG_DIR"], str(home))
                    self.assertNotIn("--resume", arguments)
                    self.assertNotIn("-r", arguments)
                    self.assertNotIn("-c", arguments)
                    self.assertNotIn("--remote-control", arguments)
                    self.assertIn(f"Take over session {row.current_session}.", opening.text)
                    self.assertTrue(opening.text.endswith("\n\nReview the staging log."))
                    _ = opening.before_prompt(herdr.SessionTranscript(home, replacement))
                    return herdr.AgentLaunched("w1:p1", herdr.PromptSubmitted(datetime.now(timezone.utc)))

                selection = [current_selection] if current_selection else ["--resume", row.current_session]
                with (patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(registry), "STAFF_ID": row.id,
                        "SHUTDOWN_STATE_DIR": str(self.root / "shutdown"), "CLAUDE_CONFIG_DIR": str(home),
                        "RELAUNCH_AGENT_TOOL": "claude", "RELAUNCH_PROMPT_DELIVERY": ""}),
                      patch.object(relaunch, "resolve_program", return_value="/fixture/claude"),
                      patch.object(member_launch, "configured_launch", return_value=configured),
                      patch.object(herdr, "restore_server"),
                      patch.object(herdr, "prepare_session_environment",
                                   return_value=herdr.PreparedAgentEnvironment(self.root, {})),
                      patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
                      patch.object(herdr, "launch_prepared_agent", side_effect=start) as takeover,
                      patch.object(subprocess, "Popen", return_value=FinishedChild()) as child):
                    status = relaunch.main(["run", "--", "claude", *selection,
                                            "--remote-control", "old", "--", "Review the staging log."])
                if pinned:
                    self.assertEqual(status, 23)
                    takeover.assert_not_called()
                    child.assert_called_once()
                    arguments = cast(list[str], child.call_args.args[0])
                    self.assertEqual(arguments[arguments.index("--resume") + 1], row.current_session)
                    self.assertNotIn("-r", arguments)
                    self.assertNotIn("-c", arguments)
                    self.assertEqual(arguments[arguments.index("-n") + 1], row.name)
                    self.assertNotIn("--remote-control", arguments)
                    self.assertEqual(child.call_args.kwargs["env"][code_mode.CODE_MODE_ENV], "1")
                else:
                    self.assertEqual(status, 0)
                    takeover.assert_called_once()
                    child.assert_not_called()
                    current = staff.by_id(row.id)
                    assert current is not None
                    self.assertEqual(current.current_session, replacement)

    def test_resume_and_account_move_name_the_recorded_command(self) -> None:
        runner = fixture_member("showrunner", name="demo")
        for unit_type in staff.UNIT_TYPES:
            with self.subTest(unit_type=unit_type):
                row = staff.ensure("unit", name=unit_type, parent=staff.ReportsTo(runner.id),
                    runtime_id=fixture_runtime_id(unit_type), unit_type=unit_type)
                text = resume_message("maintenance", unit=row, move=AccountMove("claude1", "claude2"))
                self.assertIn(f"/unit:{unit_type}", text)
                self.assertIn(f"~/.claude/commands/unit/{unit_type}.md", text)
                self.assertIn("moved from claude1 to claude2", text)
                self.assertIn("Background commands can still be running or can have finished. Follow ~/.claude/docs/direct/restart_takeover.md before repeating one.", text)

    def test_relaunch_uses_the_retained_unit_after_rename(self) -> None:
        from scripts.agents import pane_record
        from scripts.production.staff_test_support import fixture_session

        runner = fixture_member("showrunner", name="demo")
        row = staff.ensure("unit", name="merges", parent=staff.ReportsTo(runner.id),
            runtime_id=fixture_runtime_id("merges"), unit_type="merge")
        fixture_session(row.current_session, staff.ClaudeBackend())
        row = staff.rename(row.id, "renamed")
        entry = pane_record.launch("w1:p2", str(row.current_session), str(self.root), {}, ["claude"])
        environment = {"HERDR_ENV": "1", "HERDR_SESSION": "agents", "HERDR_PANE_ID": "w1:p2"}
        with (patch.object(pane_record, "matching_launch", return_value=entry),
              patch.object(worker, "resume_workers", return_value=ResumeWorkers())):
            arguments, _ = relaunch.restored_launch(["claude", "--resume", str(row.current_session)], environment)
        self.assertIn("/unit:merge", arguments[-1])
        self.assertNotIn("/unit:direct", arguments[-1])

    def test_relaunch_in_no_worker_mode_gives_the_notice_and_no_worker_lines(self) -> None:
        from scripts.agents import pane_record
        from scripts.production.staff_test_support import fixture_session
        from scripts.whoami import quota_state

        runner = fixture_member("showrunner", name="demo")
        row = staff.ensure("unit", name="held", parent=staff.ReportsTo(runner.id),
            runtime_id=fixture_runtime_id("held"), unit_type="direct")
        fixture_session(row.current_session, staff.ClaudeBackend())
        entry = pane_record.launch("w1:p2", str(row.current_session), str(self.root), {}, ["claude"])
        environment = {"HERDR_ENV": "1", "HERDR_SESSION": "agents", "HERDR_PANE_ID": "w1:p2"}
        notice = "Codex workers have no capacity. Send no assign."
        with (patch.object(pane_record, "matching_launch", return_value=entry),
              patch.object(quota_state, "no_worker_mode", return_value=True),
              patch.object(quota_state, "no_worker_notice", return_value=notice),
              patch.object(worker, "resume_workers", return_value=ResumeWorkers()) as listed):
            arguments, _ = relaunch.restored_launch(["claude", "--resume", str(row.current_session)], environment)
        listed.assert_not_called()
        self.assertIn(notice, arguments[-1])
        self.assertNotIn("Resume your workers", arguments[-1])

    def test_relaunch_of_a_paused_unit_adds_the_notice_without_reading_workers(self) -> None:
        from scripts.agents import pane_record
        from scripts.production.staff_test_support import fixture_session

        runner = fixture_member("showrunner", name="demo")
        unit = fixture_member("unit", name="paused-unit", parent=runner.id)
        fixture_session(unit.current_session, staff.ClaudeBackend())
        _ = staff.pause(unit.id, "wait for review")
        entry = pane_record.launch("w1:p2", unit.current_session, str(self.root), {}, ["claude"])
        with (patch.object(pane_record, "matching_launch", return_value=entry),
              patch.object(worker, "resume_workers") as workers):
            arguments, _ = relaunch.restored_launch(["claude", "--resume", unit.current_session],
                {"HERDR_ENV": "1", "HERDR_SESSION": "agents", "HERDR_PANE_ID": "w1:p2"})
        workers.assert_not_called()
        self.assertIn("You are paused: wait for review.", arguments[-1])
        self.assertIn("send.py pending", arguments[-1])
        self.assertNotIn("Continue where you stopped", arguments[-1])


class RelaunchTests(ShutdownTestCase):
    root: Path = Path()
    state: Path = Path()
    environment: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.root / "state"
        (self.state / "relaunch").mkdir(parents=True)
        self.environment = {"HOME": str(self.root), "PATH": os.defpath, "SHUTDOWN_STATE_DIR": str(self.state),
                            session_folder.ROOT_ENV: str(self.root / "session")}

    def start(self, child: str) -> ManagedProcess[str]:
        process = self.enterContext(launch_process(
            with_default_sigint([sys.executable, str(SUPERVISOR), "run", "--", sys.executable, "-c", child]),
            cwd=self.root, env={**self.environment, "REMOVE_ON_RELAUNCH": "old"},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        ))
        self.addCleanup(self.reap, process)
        return process

    def reap(self, process: ManagedProcess[str]) -> None:
        try:
            send_process_group(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)

    def wait_for_file(self, path: Path, process: ManagedProcess[str], *, deadline: float | None = None) -> None:
        if deadline is None:
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        while not path.exists():
            self.assertIsNone(process.poll(), "supervisor exited before its child became ready")
            if time.monotonic() >= deadline:
                self.fail(f"child did not create {path.name}")
            time.sleep(0.01)

    def waiting_child(self) -> str:
        return (
            "import os,time; from pathlib import Path; "
            "Path('child-pid').write_text(str(os.getpid())); "
            "Path('ready.tmp').write_text(str(os.getppid())); os.replace('ready.tmp', 'ready'); "
            "\nwhile not Path('release').exists(): time.sleep(.01)\n"
            "Path('released').touch()\n"
            "raise SystemExit(7)"
        )

    def request(self, pid: int, *, previous_child: int | None = None) -> Path:
        destination = self.root / "next cwd"
        destination.mkdir(exist_ok=True)
        output = self.root / "observation.json"
        check_reaped = "" if previous_child is None else (
            f"try:\n os.getpgid({previous_child})\n"
            "except ProcessLookupError:\n pass\n"
            "else:\n raise AssertionError('the original child still exists')\n"
        )
        child = (
            "import json,os; from pathlib import Path\n"
            f"{check_reaped}"
            f"Path({str(output)!r}).write_text(json.dumps({{'parent':os.getppid(),"
            "'process_group':os.getpgrp(),"
            "'cwd':os.getcwd(),'marker':os.environ.get('RELAUNCH_MARKER',''),"
            "'removed':'REMOVE_ON_RELAUNCH' not in os.environ})); raise SystemExit(11)"
        )
        request = self.state / "relaunch" / f"{pid}.json"
        _ = request.write_text(json.dumps({"argv": [sys.executable, "-c", child],
            "cwd": str(destination), "environment": {"RELAUNCH_MARKER": "new account"},
            "unset": ["REMOVE_ON_RELAUNCH"], "written_at": "2026-10-14T18:22:35+00:00",
            "note": "restarting fixture on its target account"}), encoding="utf-8")
        return request

    def assert_relaunched(self, process: ManagedProcess[str], request: Path, *, deadline: float | None = None) -> None:
        timeout = TEST_HANG_GUARD_SECS if deadline is None else max(0, deadline - time.monotonic())
        stdout, stderr = process.communicate(timeout=timeout)
        self.assertEqual(process.returncode, 11, stderr)
        observed = cast(RelaunchObservation, json.loads((self.root / "observation.json").read_text()))
        self.assertEqual(observed["parent"], process.pid)
        self.assertEqual(observed["process_group"], process.pid)
        self.assertEqual(observed["cwd"], str(self.root / "next cwd"))
        self.assertEqual(observed["marker"], "new account")
        self.assertTrue(observed["removed"])
        self.assertEqual(stdout.count("restarting fixture on its target account\n"), 1)
        self.assertFalse(request.exists(), "a consumed request could launch twice")

    def test_resume_message_names_busy_dispatch(self) -> None:
        from scripts.lib.resume_message import AccountMove, BusyPass, IdleWorker, PaneWorkerResume, ResumeWorkers, resume_message
        from scripts.production import staff

        workers = ResumeWorkers(panes=(PaneWorkerResume(staff.StaffId("busy-id"), BusyPass("dispatch-id")),
                                      PaneWorkerResume(staff.StaffId("idle-id"), IdleWorker())))
        text = resume_message("a shutdown", move=AccountMove("source", "destination"), workers=workers)
        self.assertIn("for messages kept while you were down, then continue from there; if you were waiting on the user, keep waiting.", text)
        self.assertIn("moved from source to destination", text)
        self.assertIn("Background commands can still be running or can have finished. Follow ~/.claude/docs/direct/restart_takeover.md before repeating one.",
                      text.splitlines()[1])
        self.assertEqual(text.count("Worker busy-id: busy dispatch dispatch-id"), 1)
        self.assertEqual(text.count("Worker idle-id: idle"), 1)
        self.assertNotIn("implement.sh", resume_message("a shutdown"))

    def test_resume_message_lists_every_idle_director_worker(self) -> None:
        from scripts.lib.resume_message import IdleWorker, PaneWorkerResume, ResumeWorkers, resume_message
        from scripts.production import staff

        text = resume_message("a shutdown", workers=ResumeWorkers(panes=[
            PaneWorkerResume(staff.StaffId(name), IdleWorker()) for name in ("impl-id", "review-id")]))
        self.assertIn("You were stopped and resumed because a shutdown.", text)
        self.assertIn("Background commands can still be running or can have finished. Follow ~/.claude/docs/direct/restart_takeover.md before repeating one.",
                      text.splitlines()[1])
        self.assertIn("for messages kept while you were down", text)
        for name in ("impl-id", "review-id"):
            self.assertEqual(text.count(f"Worker {name}: idle"), 1)
        self.assertNotIn("Continue pass", text)

    def test_director_note_keeps_the_saved_assignment_prompt_and_uses_one_receipt(self) -> None:
        import shlex
        from scripts.herdr.test_worker_panes import WorkerPaneTests
        from scripts.herdr import worker_panes
        from scripts.lib import atomic_file, unit_runs
        from scripts.lib.resume_message import resume_message
        from scripts.production import staff, worker, worker_admission

        fixture = WorkerPaneTests("runTest")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        row, source, dispatch = fixture.resume_fixture()
        state_path = fixture.root / "run/progress_history_state.json"
        state = cast(dict[str, object], json.loads(state_path.read_text()))
        passes = cast(dict[str, dict[str, object]], state["pass"])
        command = ("bash", "assign.sh", "--role", "impl", "--prompt", str(fixture.root / "saved prompt.md"))
        passes[row.name]["worker_id"] = row.id
        passes[row.name]["launcher_command"] = list(command)
        for status in ("unsubmitted", "submitted", "done", "completed"):
            with self.subTest(status=status):
                passes[row.name]["status"] = "completed" if status == "completed" else "active"
                atomic_file.write_text_atomic(state_path, json.dumps(state))
                entry = {"type": "user", "message": {"role": "user",
                         "content": f"End your final reply with DONE {dispatch}."}}
                text = "" if status == "unsubmitted" else json.dumps(entry) + "\n"
                if status == "done":
                    text += json.dumps({"type": "assistant", "message": {"role": "assistant", "content": "DONE " + dispatch}}) + "\n"
                atomic_file.write_text_atomic(source, text)
                with (patch.object(unit_runs, "held", return_value=[str(fixture.root / "run")]),
                      patch.object(worker_panes, "dispatch_role", wraps=worker_panes.dispatch_role) as roles,
                      patch.object(worker_admission, "transcript_entries", wraps=worker_admission.transcript_entries) as reads):
                    note = resume_message("a shutdown", workers=worker.resume_workers(fixture.parent.id, staff.snapshot()))
                if status == "unsubmitted":
                    self.assertIn(shlex.join(command), note)
                    self.assertNotIn("resume-prompt.md", note)
                    self.assertNotIn("Continue pass", note)
                elif status == "submitted":
                    self.assertIn("Continue pass " + dispatch, note)
                    self.assertNotIn("assign.sh", note)
                else:
                    self.assertNotIn(str(row.id), note)
                    self.assertNotIn(dispatch, note)
                self.assertEqual(reads.call_count, int(status != "completed"))
                roles.assert_not_called()

    def test_resume_message_continues_only_the_recipients_own_pass(self) -> None:
        from scripts.lib.resume_message import AccountMove, BusyPass, resume_message

        text = resume_message("quota", move=AccountMove("source", "destination"), own_pass=BusyPass("own-dispatch"))
        self.assertIn("You were stopped and resumed because quota.", text)
        self.assertIn("moved from source to destination", text)
        self.assertIn("Continue pass own-dispatch in this conversation. Keep the same pass id.", text)
        self.assertNotIn("Worker ", text)
        self.assertEqual(text.count('<system-reminder source="script">'), 1)


    def test_child_environment_marks_supervision_without_changing_the_parent(self) -> None:
        program = self.root / ".local/bin/claude"
        program.parent.mkdir(parents=True)
        _ = program.write_text("#!/bin/sh\nexit 99\n")
        program.chmod(0o700)
        session_root = self.root / "session"
        session_root.mkdir(exist_ok=True)
        with (patch.dict(os.environ, {"HOME": str(self.root),
                  "SHUTDOWN_STATE_DIR": str(self.state), "PRESERVED_MARKER": "keep",
                  "SESSION_TEMP_ROOT": str(session_root)}, clear=True),
              patch.object(subprocess, "Popen", return_value=FinishedChild()) as launch):
            self.assertEqual(relaunch.run(["claude", "--resume", "conversation-id"]), 23)
            self.assertNotIn("RELAUNCH_SUPERVISED", os.environ)
        launch.assert_called_once()
        command = cast(list[str], launch.call_args.args[0])
        self.assertEqual(command[:4], [sys.executable, str(Path(accounts.__file__).resolve()),
                                      "exec-prepared", "claude"])
        environment = cast(dict[str, str], launch.call_args.kwargs["env"])
        with (patch.dict(os.environ, environment, clear=True),
              patch.object(os, "execvpe") as execute):
            _ = accounts.main(command[2:])
        execute.assert_called_once()
        self.assertEqual(execute.call_args.args[0], str(program))
        self.assertEqual(execute.call_args.args[1], [str(program), "--resume", "conversation-id"])
        child_environment = cast(dict[str, str], execute.call_args.args[2])
        self.assertEqual(child_environment["RELAUNCH_SUPERVISED"], "1")
        self.assertEqual(child_environment["PRESERVED_MARKER"], "keep")
        folder = session_root / Path.cwd().name
        self.assertEqual(child_environment["TMPDIR"], str(folder))
        self.assertEqual(child_environment["CLAUDE_SESSION_FOLDER"], folder.name)
        self.assertEqual(os.readlink(session_root / ".id" / "conversation-id"), folder.name)

    def test_agent_launch_inside_a_staff_operation_removes_its_descriptor(self) -> None:
        from scripts.production import staff

        command = [sys.executable, "-c", "import os; print('STAFF_OPERATION_FD' in os.environ)"]
        shell = str(SUPERVISOR.parents[1] / "agents/models_config.sh")
        with (patch.dict(os.environ, {"HOME": str(self.root), "SHUTDOWN_STATE_DIR": str(self.state)}),
              staff.operation()):
            descriptor = os.environ["STAFF_OPERATION_FD"]
            for argv in ([sys.executable, str(SUPERVISOR), "run", "--", *command],
                         ["bash", "-c", 'source "$1"; models_agent_environment; shift; exec "$@"', "launch", shell, *command]):
                with self.subTest(launcher=argv[0]):
                    child = subprocess.run(argv, cwd=self.root, capture_output=True, text=True,
                                           timeout=TEST_HANG_GUARD_SECS, check=False)
                    self.assertEqual(child.returncode, 0, child.stderr)
                    self.assertEqual(child.stdout, "False\n")
            self.assertEqual(os.environ["STAFF_OPERATION_FD"], descriptor)

    def test_director_resume_without_a_pane_marker_names_its_workers(self) -> None:
        from scripts.production import staff
        from scripts.production.staff_test_support import fixture_member, fixture_worker, fixture_session
        from scripts.agents import pane_record

        with patch.dict(os.environ, {"HOME": str(self.root), "ROSTER_RUN_ROOT": str(self.root / "runs"),
                                     "UNIT_RUN_DIR": "", "PLAN_DELEGATE_BOARD_DIR": ""}):
            runner = fixture_member("showrunner", name="TEST-showrunner")
            director = fixture_member("unit", name="TEST-director", parent=runner.id,
                                      worktree=staff.PresentWorktree("natedev", self.root))
            fixture_session(director.current_session, staff.ClaudeBackend())
            workers = [fixture_worker(name, director.id) for name in ("impl", "review")]
            entry = pane_record.launch("w1:p2", director.current_session, str(self.root), {}, ["claude"])
            from scripts.agents.test_pane_record_recovery import FakeClient
            from scripts.herdr import herdr

            client = FakeClient([{"pane_id": "w1:p2", "label": director.name, "workspace_id": "w1"}])
            with (patch.object(pane_record, "RECORD_DIR", self.root / "panes"),
                  patch.object(herdr, "Herdr", return_value=client)):
                pane_record.write("agents", entry)
                arguments, _ = relaunch.restored_launch(["claude", "--resume", director.current_session],
                    {"HERDR_ENV": "1", "HERDR_SESSION": "agents", "HERDR_PANE_ID": "w1:p2"})
        prompt = arguments[-1]
        self.assertIn("You were stopped and resumed", prompt)
        for row in workers:
            self.assertIn(f"Worker {row.id}: idle", prompt)
        self.assertEqual(prompt.count('<system-reminder source="script">'), 1)

    def test_no_request_preserves_the_child_exit_code(self) -> None:
        process = self.start("raise SystemExit(23)")
        stdout, stderr = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 23, stderr)
        self.assertEqual(stdout, "")

    def test_herdr_relaunch_restores_its_conversation_marks_and_one_resume_note(self) -> None:
        from scripts.agents import pane_record
        from scripts.agents.stop_resume import resume_message

        program = self.root / ".local/bin/claude"
        program.parent.mkdir(parents=True)
        output = self.root / "child.json"
        _ = program.write_text(f"#!{sys.executable}\nimport json,os,sys\n"
            + f"open({str(output)!r},'w').write(json.dumps({{'argv':sys.argv[1:],'marks':"
            + "{k:v for k,v in os.environ.items() if k.startswith('SHOWRUNNER_') or k in ('STAFF_ID','CLAUDE_CODE_SESSION_ID')}}))\n")
        program.chmod(0o700)
        environment = {**self.environment, "HERDR_ENV": "1",
            "HERDR_SESSION": "agents", "HERDR_PANE_ID": "w1:p2", "HERDR_BIN": MISSING_HERDR_BIN,
            "HERDR_PANE_RECORD_DIR": str(self.root / "panes")}
        native = {"CLAUDE_CODE_SESSION_ID": "2d058b83-b9da-46fd-9e87-877cd3f50a52"}
        marks = {"SHOWRUNNER_UNIT": "demo", "SHOWRUNNER_UNIT_ID": "alpha", **native}
        retained = pane_record.launch("w1:p2", "2d058b83-b9da-46fd-9e87-877cd3f50a52", str(self.root), {}, ["claude"])
        retained["environment"] = marks
        with patch.object(pane_record, "RECORD_DIR", self.root / "panes"):
            pane_record.write("agents", retained)
        for identity, prompt in (("2d058b83-b9da-46fd-9e87-877cd3f50a52", []), ("2d058b83-b9da-46fd-9e87-877cd3f50a52", ["existing resume prompt"]),
                                 ("8b6ff791-f212-484b-828b-8970d9524043", []), ("2d058b83-b9da-46fd-9e87-877cd3f50a52", [])):
            with self.subTest(identity=identity, prompt=prompt):
                arguments = ["claude", "--remote-control", "alpha 2026-10-31", "--settings", "{}", "--resume", identity, *prompt]
                child = subprocess.run([sys.executable, str(SUPERVISOR), "run", "--", *arguments],
                    cwd=self.root, env=environment, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
                self.assertEqual(child.returncode, 0, child.stderr)
                observed = cast(dict[str, object], json.loads(output.read_text()))
                expected = arguments[1:]
                if identity == "2d058b83-b9da-46fd-9e87-877cd3f50a52" and not prompt:
                    expected = [*expected, resume_message("you were stopped and resumed")]
                self.assertEqual(observed["argv"], expected)
                self.assertEqual(observed["marks"], native if identity == "2d058b83-b9da-46fd-9e87-877cd3f50a52" else {})

        from scripts.production import staff

        from scripts.herdr import pane_launch
        from scripts.herdr.test_worker_panes import WorkerPaneTests
        from dataclasses import replace

        case = WorkerPaneTests("runTest")
        case.setUp()
        self.addCleanup(case.doCleanups)
        _ = case.enterContext(patch.object(pane_record, "RECORD_DIR", pane_launch.record_directory()))
        owner = case.worker("selected-native")
        foreign = replace(owner, id=staff.StaffId("foreign-native"),
                          current_session=staff.StaffId("019b3a40-4250-7000-8000-000000000199"))
        case.world.add(owner, "w1:p7", label="misleading-current")
        case.world.add(foreign, "w1:p8", label=owner.name)
        case.world.locations["w1:p7"]["agent_session"] = {"value": "stale-report"}
        case.world.locations["w1:p8"]["agent_session"] = {"value": owner.current_session}
        case.world.record(owner, "w1:p8")
        entries = pane_record.read("agents")
        _ = entries.pop("w1:p7", None)
        pane_record.save("agents", entries)

        with self.subTest(record="reused pane"):
            arguments = ["claude", "--resume", str(owner.current_session)]
            resumed = relaunch.restored_launch(arguments,
                {"HERDR_ENV": "1", "HERDR_SESSION": "agents", "HERDR_PANE_ID": "w1:p7"})[0]
            self.assertEqual(resumed, [*arguments, resume_message("you were stopped and resumed")])


    def test_explicit_move_account_replaces_the_saved_launch_account(self) -> None:
        from scripts.agents import pane_record
        from scripts.production import session_staff

        entry = pane_record.launch("w1:p2", "session", str(self.root),
            {"CLAUDE_CONFIG_DIR": str(self.root / ".claude2"), "ENABLE_TOOL_SEARCH": "true"}, ["claude"])
        environment = {"HERDR_ENV": "1", "HERDR_PANE_ID": "w1:p2", "RELAUNCH_PROMPT_DELIVERY": "pane",
            "CLAUDE_CONFIG_DIR": str(self.root / ".claude5"),
            "CLAUDE_CODE_REMOTE_MEMORY_DIR": str(self.root / ".claude5/memory")}
        with (patch.dict(os.environ, {"HOME": str(self.root)}),
              patch.object(pane_record, "matching_launch", return_value=entry),
              patch.object(session_staff, "record_membership", return_value=entry)):
            _, restored = relaunch.restored_launch(["claude", "--resume", "session"], environment)
        self.assertEqual(restored["CLAUDE_CONFIG_DIR"], environment["CLAUDE_CONFIG_DIR"])
        self.assertEqual(restored["CLAUDE_CODE_REMOTE_MEMORY_DIR"], environment["CLAUDE_CODE_REMOTE_MEMORY_DIR"])
        self.assertEqual(restored["ENABLE_TOOL_SEARCH"], "true")

    def test_pane_delivery_does_not_add_a_second_prompt(self) -> None:
        from scripts.agents import pane_record
        from scripts.production import session_staff

        entry = pane_record.launch("w1:p2", "session", str(self.root), {}, ["claude"])
        environment = {"HERDR_ENV": "1", "HERDR_PANE_ID": "w1:p2", "RELAUNCH_PROMPT_DELIVERY": "pane"}
        with (patch.object(pane_record, "matching_launch", return_value=entry),
              patch.object(session_staff, "record_membership", return_value=entry)):
            arguments, _ = relaunch.restored_launch(["claude", "--resume", "session"], environment)
        self.assertEqual(arguments, ["claude", "--resume", "session"])

    def test_enveloped_resume_needs_no_source_record(self) -> None:
        from scripts.agents import pane_record
        from scripts.production import session_staff
        from scripts.lib import script_prompts

        entry = pane_record.launch("w1:p2", "session", str(self.root), {}, ["claude"])
        with (patch.object(pane_record, "matching_launch", return_value=entry),
              patch.object(session_staff, "record_membership", return_value=entry),
              patch.object(script_prompts, "record", side_effect=AssertionError("recorded resume"))):
            arguments, _ = relaunch.restored_launch(["claude", "--resume", "session"],
                {"HERDR_ENV": "1", "HERDR_PANE_ID": "w1:p2"})
        self.assertTrue(arguments[-1].startswith('<system-reminder source="script">'))

    def test_staged_request_relaunches_with_same_parent_pid_and_new_environment(self) -> None:
        process = self.start(self.waiting_child())
        self.wait_for_file(self.root / "ready", process)
        self.assertEqual(int((self.root / "ready").read_text()), process.pid)
        request = self.request(process.pid)
        _ = (self.root / "release").touch()
        self.assert_relaunched(process, request)

    def test_staged_request_relaunches_in_the_worktrees_new_folder(self) -> None:
        process = self.start(self.waiting_child())
        self.wait_for_file(self.root / "ready", process)
        request = self.request(process.pid)
        old = self.root / "next cwd"
        new = self.root / "moved cwd"
        identity = worktree_records.FolderIdentity.read(old)
        _ = old.rename(new)
        move = worktree_records.WorktreeMove(old, new, "fixture", "unit", "edit",
                                             worktree_records.MoveOutput.LIVE_UNIT)
        journal = worktree_records.MoveJournal(move, identity, identity, "", Path(".git"), (),
                                               worktree_records.MoveStage.FINISHED)
        state = self.root / ".local/state/worktrees"
        with patch.dict(os.environ, {"WORKTREES_STATE_DIR": str(state)}):
            worktree_records.write_move(journal)
        self.assertFalse(os.path.lexists(old))
        _ = (self.root / "release").touch()
        _, errors = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 11, errors)
        observed = cast(RelaunchObservation, json.loads((self.root / "observation.json").read_text()))
        self.assertEqual(observed["cwd"], str(new))
        self.assertFalse(request.exists())
        self.assertFalse(os.path.lexists(old))

    def test_hold_keeps_supervisor_alive_until_a_late_request_arrives(self) -> None:
        process = self.start(self.waiting_child())
        self.wait_for_file(self.root / "ready", process)
        hold = self.state / "relaunch" / f"{process.pid}.hold"
        hold.touch()
        (self.root / "release").touch()
        assert process.stdout is not None
        with selectors.DefaultSelector() as selector:
            _ = selector.register(process.stdout, selectors.EVENT_READ)
            self.assertTrue(selector.select(timeout=TEST_HANG_GUARD_SECS), "hold did not announce its wait")
            line = cast(str, process.stdout.readline())
        self.assertEqual(line, "claude stopped for a restart; waiting for it here\n")
        self.assertIsNone(process.poll())
        request = self.request(process.pid)
        self.assert_relaunched(process, request)

    def test_hold_expiry_frees_the_window_and_preserves_child_exit_code(self) -> None:
        process = self.start(self.waiting_child())
        self.wait_for_file(self.root / "ready", process)
        hold = self.state / "relaunch" / f"{process.pid}.hold"
        hold.touch()
        expires_soon = time.time() - 299
        os.utime(hold, (expires_soon, expires_soon))
        (self.root / "release").touch()
        stdout, stderr = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, 7, stderr)
        self.assertEqual(stdout.count("claude stopped for a restart; waiting for it here\n"), 1)
        self.assertIn("no restart came; this window is free\n", stdout)
        self.assertFalse(hold.exists())

    def test_supervisor_interrupt_allows_a_restart_after_the_child_exits(self) -> None:
        process = self.start(self.waiting_child())
        self.wait_for_file(self.root / "ready", process)
        previous_child = int((self.root / "child-pid").read_text())
        request = self.request(process.pid, previous_child=previous_child)
        os.kill(process.pid, signal.SIGINT)
        assert process.stdout is not None
        with selectors.DefaultSelector() as selector:
            _ = selector.register(process.stdout, selectors.EVENT_READ)
            self.assertFalse(selector.select(timeout=1), "restart began before the child was released")
        self.assertTrue(request.exists())
        (self.root / "release").touch()
        self.assert_relaunched(process, request)
        self.assertTrue((self.root / "released").exists())

    def test_group_hangup_ends_the_supervisor_and_child(self) -> None:
        process = self.start(self.waiting_child())
        self.wait_for_file(self.root / "ready", process)
        request = self.request(process.pid)
        send_process_group(process.pid, signal.SIGHUP)
        # The child keeps both output pipes open until it exits.
        _, stderr = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(process.returncode, -signal.SIGHUP, stderr)
        self.assertFalse((self.root / "released").exists())
        self.assertTrue(request.exists())

    def test_supervisor_pid_term_leaves_the_child_running(self) -> None:
        process = self.start(self.waiting_child())
        self.wait_for_file(self.root / "ready", process)
        request = self.request(process.pid)
        os.kill(process.pid, signal.SIGTERM)
        self.assertEqual(process.wait(timeout=TEST_HANG_GUARD_SECS), -signal.SIGTERM)
        (self.root / "release").touch()
        _, stderr = process.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertTrue((self.root / "released").exists(), stderr)
        self.assertTrue(request.exists())

    def test_terminal_group_interrupt_reaches_child_and_supervisor_can_relaunch(self) -> None:
        child = (
            "import os,signal,time; from pathlib import Path\n"
            "try:\n"
            " Path('ready.tmp').write_text(str(os.getpgrp())); os.replace('ready.tmp', 'ready')\n"
            " while True: time.sleep(.01)\n"
            "except KeyboardInterrupt:\n"
            " Path('interrupted').write_text(str(signal.SIGINT)); raise SystemExit(17)\n"
        )
        # Leave time for cleanup before the 60-second watchdog stops the test.
        deadline = time.monotonic() + 30
        process = self.start(child)
        self.wait_for_file(self.root / "ready", process, deadline=deadline)
        self.assertEqual(int((self.root / "ready").read_text()), process.pid)
        request = self.request(process.pid)
        send_process_group(process.pid, signal.SIGINT)
        self.assert_relaunched(process, request, deadline=deadline)
        self.assertEqual((self.root / "interrupted").read_text(), str(signal.SIGINT))

    def test_resume_message_keeps_busy_and_idle_claude_children(self) -> None:
            from scripts.lib.resume_message import Idle, Resumable, ResumeWorkers, resume_message
            from scripts.lib.resume_message import ClaudeChildResume

            seats = [ClaudeChildResume(run_dir=str(self.root), seat=name, role="impl", staff_id=name,
                                turn_live=busy, launcher_command=[]) for name, busy in (("busy", True), ("idle", False))]
            with patch("scripts.lib.resume_message.resume_worker_command", return_value="saved assignment") as command:
                text = resume_message("a shutdown", workers=ResumeWorkers(results=[Resumable(seats[0]), Idle(seats[1])], cwd=str(self.root)))
            command.assert_called_once_with(seats[0], str(self.root))
            self.assertIn("busy (impl, was working): saved assignment", text)
            self.assertIn("idle (impl, idle): paused on its thread", text)
            self.assertIn("for messages kept while you were down", text)


if __name__ == "__main__":
    _ = unittest.main()

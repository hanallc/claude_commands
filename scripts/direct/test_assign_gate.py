"""Check launch refusal before backend access and verify the actual parent route."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import subprocess
from typing import cast
import unittest
from unittest.mock import patch

from scripts.agents import codex_test_support as codex_fixture
from scripts.direct import assign_gate
from scripts.direct.assign_launcher_test_support import ASSIGN, AssignLauncherFixture
from scripts.production import staff, test_holds
from scripts.production.staff_test_support import fixture_worker
from scripts.whoami import quota_state

ROOT = Path(__file__).resolve().parents[2]
PYTHON = ROOT / 'scripts/lib/py'
setUpModule = codex_fixture.setUpModule


class AssignGateTests(unittest.TestCase):

    def test_direct_shell_launchers_refuse_before_argument_validation(self) -> None:
        for script in ('direct/review.sh',
                       'agents/agent_exec.sh'):
            with self.subTest(script=script):
                result = subprocess.run(['bash', str(ROOT / 'scripts' / script)],
                                        text=True, capture_output=True, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stderr.strip(), assign_gate.REFUSAL)
                self.assertEqual(result.stdout, '')

    def test_assign_parent_passes(self) -> None:
        result = subprocess.CompletedProcess([], 0, f'1 python3 {assign_gate.ASSIGN}\n', '')
        with patch.object(subprocess, 'run', return_value=result):
            self.assertTrue(assign_gate.called_by_assign())

    def test_apostrophe_in_launch_argument_passes_the_gate(self) -> None:
        result = subprocess.CompletedProcess([], 0, f"1 python3 {assign_gate.ASSIGN} --fix-cause it's the launch argument\n", '')
        with patch.object(subprocess, 'run', return_value=result):
            self.assertTrue(assign_gate.called_by_assign())

    def test_exec_hop_reaches_the_assign_parent(self) -> None:
        for launcher, interpreter in ((ROOT / 'scripts/agents/agent_exec.sh', 'bash'),):
            with self.subTest(launcher=launcher):
                replies = [subprocess.CompletedProcess([], 0, f'2 {interpreter} {launcher}\n', ''),
                           subprocess.CompletedProcess([], 0, f'1 python3 {assign_gate.ASSIGN}\n', '')]
                with patch.object(subprocess, 'run', side_effect=replies):
                    self.assertTrue(assign_gate.called_by_assign())

    def test_worker_between_assign_and_caller_refuses(self) -> None:
        result = subprocess.CompletedProcess([], 0, '1 codex exec worker\n', '')
        with patch.object(subprocess, 'run', return_value=result):
            self.assertFalse(assign_gate.called_by_assign())


class AssignmentFormsTests(AssignLauncherFixture):




    def test_behavior_review_requires_its_pane_name_role_and_reply_file(self) -> None:
        required = ["--role", "review", "--operation", "astra-review", "--target", "consultation-pane",
                    "--new-worker", "behavior-reviewer", "--prompt", str(self.prompt),
                    "--reply-file", str(self.session_dir / "review.md")]
        together = "--target consultation-pane and --operation astra-review are valid only together"
        for option, reason in (("--new-worker", "astra-review requires --new-worker"),
                               ("--role", "astra-review requires --role review"),
                               ("--reply-file", "astra-review requires --reply-file"),
                               ("--target", together), ("--operation", together)):
            with self.subTest(option=option):
                arguments = required.copy()
                index = arguments.index(option)
                if option == "--role":
                    arguments[index + 1] = "implement"
                else:
                    del arguments[index:index + 2]
                result = self.run_launcher(["bash", str(ASSIGN), *arguments])
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(reason, result.stderr)
                self.assertEqual(self.native.fixture.world.launches, [])

    def test_old_astra_review_form_names_the_reviewer_command(self) -> None:
        result = self.run_launcher(["bash", str(ASSIGN), "--role", "review", "--operation", "astra-review",
                                    "--new-worker", "reviewer", "--prompt", str(self.prompt), "--session-dir", str(self.session_dir)])
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('~/.claude/scripts/direct/assign.sh --role reviewer --document "<document>" --focus "<focus>"', result.stderr)
        self.assertEqual(self.native.fixture.world.launches, [])

    def test_removed_transport_routes_refuse(self) -> None:
        for route in ('--transport', '--legacy'):
            with self.subTest(route=route):
                result = self.run_launcher(['bash', str(ASSIGN), route, 'start'])
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(self.native.fixture.world.launches, [])

    def test_refused_admission_starts_no_worker(self) -> None:
        row = fixture_worker("not-a-director", self.native.fixture.parent.id,
                             backend=staff.CodexBackend(self.native.fixture.root / "codex"))
        with patch.dict(os.environ, {"CODEX_THREAD_ID": row.current_session, "CLAUDE_CODE_SESSION_ID": ""}):
            result = self.launch("review", "--new-worker", "review")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("caller is not a unit or showrunner", (self.session_dir / "phases/7/review_agent_1.log").read_text())
        self.assertEqual(self.native.fixture.world.launches, [])

    def test_no_worker_mode_refuses_before_any_run_state(self) -> None:
        hold_state = self.session_dir.parent / "hold-state"
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": str(hold_state)})))
        state = self.session_dir / "progress_history_state.json"
        before = state.read_text()
        until = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=1)
        hold_reason = f'a hold of nate is in force until {until.isoformat()}: "{test_holds.WORKER_HOLD_QUOTE}"; no worker starts'
        for no_worker_mode, reason in ((True, quota_state.NO_WORKER_START), (False, hold_reason)):
            with (self.subTest(reason=reason),
                  patch.object(quota_state, "no_worker_mode", return_value=no_worker_mode)):
                if not no_worker_mode:
                    added = test_holds.add_fixture_hold("workers", self.prompt, until)
                    self.assertEqual(added.returncode, 0, added.stdout + added.stderr)
                result = self.launch("implement")
                self.assertEqual((result.returncode, result.stdout, result.stderr), (2, "", f"assign.sh: {reason}\n"))
                self.assertEqual(self.native.fixture.world.launches, [])
                self.assertEqual(self.turn_starts, 0)
                self.assertEqual(state.read_text(), before)

        (hold_state / "holds.json").unlink()
        _ = self.successful("implement")
        self.assertEqual(self.turn_starts, 1)


if __name__ == '__main__':
    _ = unittest.main()

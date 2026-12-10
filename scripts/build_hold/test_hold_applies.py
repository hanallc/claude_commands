"""Hold decisions use only temporary holder and release directories."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import override
from unittest import mock

from scripts.build_hold.override_guard import require_checkout

require_checkout(Path(__file__))


from scripts.build_hold import hold_applies
from scripts.build_hold import build_hold
from scripts.build_targets import build_targets

SCRIPT = Path(__file__).with_name("hold_applies.py")
REFUSAL = ("natedev builds are held by builder (for app test, release eta unknown) | nate's words: not recorded. "
           "Keep working, writes included. Use verify.sh: eligible steps go to the Mac; other steps wait. "
           "Raw cargo and gate jobs must wait for the hold to end.")


class TemporaryHoldTest(unittest.TestCase):
    root: Path = Path()
    holders: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.holders = self.root / "holders"
        targets = self.root / "build_targets.conf"
        _ = targets.write_text("targets=natedev\nkind.natedev=local\nplatform.natedev=linux\n"
                               + "# whole: 1..2147483647\nstall_timeout_seconds=120\n")
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.root),
            "BUILD_HOLD_DIR": str(self.holders),
            "BUILD_HOLD_RELEASE_DIR": str(self.root / "release"),
            "BUILDLOG_DIR": str(self.root / "buildlog"),
            "MAC_TEST_STATE_DIR": str(self.root / "mac"),
            "VERIFY_STEPS_DIR": str(self.root / "steps"),
            "VERIFY_PROC_ROOT": str(self.root / "proc"),
            "CONF_DIR": str(Path(targets).parent),
            "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"),
            "CLAUDE_CODE_SESSION_ID": "caller",
            "STAFF_FILE": str(self.root / "staff.json"),
            "UNIT_RUN_DIR": "", "UNIT_SESSION_DIR": "",
            "PLAN_DELEGATE_BOARD_DIR": "", "PLAN_DELEGATE_SESSION_DIR": "",
        }))

    def hold(self, key: str = "other", name: str = "builder") -> None:
        self.holders.mkdir(exist_ok=True)
        _ = (self.holders / key).write_text(json.dumps({
            "holder": name, "since": "2026-10-28T12:00:00+00:00",
            "for": "app test", "release_eta": "unknown",
        }))

    def unreadable(self) -> None:
        # A file in place of the directory fails even when tests run as root.
        _ = self.holders.write_text("not a directory\n")

    def releasing(self, *keys: str) -> None:
        cycle_id = "a" * 32
        release = self.root / "release"
        cycle_dir = release / cycle_id
        cycle_dir.mkdir(parents=True)
        cycle: build_hold.HoldCycle = {
            "id": cycle_id, "opened_at": "2026-10-28T12:00:00+00:00",
            "holders": {path.name: {"since": "2026-10-28T12:00:00+00:00",
                                    "released_at": "2026-10-28T13:00:00+00:00" if path.name in keys else ""}
                        for path in self.holders.iterdir()},
            "recipients": {}, "entries": [], "release_started_at": "2026-10-28T13:00:00+00:00",
        }
        _ = (cycle_dir / "cycle.json").write_text(json.dumps(cycle))
        _ = (release / "current").write_text(cycle_id + "\n")


class HoldAppliesTest(TemporaryHoldTest):
    def assert_cli(self, status: int, refusal: str = "", *, in_process: bool = False) -> None:
        """Check the exit, output and errors of the command.

        One test for each exit status starts the script as a new process; it proves the entry.
        The other tests call the same main in the test process.
        """
        if in_process:
            output, errors = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(errors):
                returncode = hold_applies.main()
            stdout, stderr = output.getvalue(), errors.getvalue()
        else:
            done = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True, check=False)
            returncode, stdout, stderr = done.returncode, done.stdout, done.stderr
        self.assertEqual(returncode, status, stderr)
        self.assertEqual(stdout, refusal + "\n" if refusal else "")
        if status == 2:
            self.assertIn("natedev hold state cannot be read:", stderr)
        else:
            self.assertEqual(stderr, "")

    def test_no_hold(self) -> None:
        self.assertEqual(hold_applies.hold_applies(), "")
        self.assert_cli(1)
        self.holders.mkdir()
        self.assert_cli(1, in_process=True)

    def test_caller_is_the_only_holder(self) -> None:
        self.hold("caller")
        self.assertEqual(hold_applies.hold_applies(), "")
        self.assert_cli(1, in_process=True)

    def test_another_session_holds(self) -> None:
        self.hold()
        self.assertEqual(hold_applies.hold_applies(), REFUSAL)
        self.assert_cli(0, REFUSAL)
        proc = self.root / "proc"
        for pid, parent in ((10, 1), (20, 10), (30, 1), (40, 1)):
            directory = proc / str(pid)
            directory.mkdir(parents=True)
            fields = ["S", str(parent), *(["0"] * 17), str(pid * 100)]
            _ = (directory / "stat").write_text(f"{pid} (gate) " + " ".join(fields))
        holder = self.holders / "other"
        _ = holder.write_text(json.dumps({
            "holder": "builder", "since": "2026-10-28T12:00:00+00:00",
            "for": "app test", "release_eta": "unknown",
            "keep": [{"pid": 10, "start_time": "1000"}, {"pid": 40, "start_time": "3999"}],
        }))
        for pid, refusal in ((10, ""), (20, ""), (30, REFUSAL), (40, REFUSAL), (50, REFUSAL)):
            with self.subTest(caller_pid=pid), mock.patch.object(build_hold, "PROC_ROOT", proc), \
                 mock.patch.object(os, "getpid", return_value=pid):
                self.assertEqual(hold_applies.hold_applies(), refusal)
                holds = build_hold.home_holds(self.holders)
                self.assertTrue(holds.in_force)
                self.assertEqual(build_targets.caller_waits_on_hold(holds, self.holders), bool(refusal))

    def test_another_holder_alongside_caller(self) -> None:
        self.hold("caller", "caller builder")
        self.hold()
        refusal = hold_applies.hold_applies()
        self.assertIn("caller builder (for app test, release eta unknown)", refusal)
        self.assertIn("builder (for app test, release eta unknown)", refusal)
        self.assert_cli(0, refusal, in_process=True)

    def test_release_record_never_admits_while_holder_file_exists(self) -> None:
        self.hold()
        self.releasing("other")
        self.assertTrue((self.holders / "other").is_file())
        self.assertEqual(hold_applies.hold_applies(), REFUSAL)
        self.assert_cli(0, REFUSAL, in_process=True)

    def test_refusal_names_every_present_holder_despite_release_record(self) -> None:
        self.hold()
        self.hold("released", "released builder")
        self.releasing("released")
        refusal = hold_applies.hold_applies()
        self.assertIn("released builder", refusal)
        self.assertIn("builder (for app test", refusal)
        self.assert_cli(0, refusal, in_process=True)

    def test_another_present_holder_blocks_the_caller_despite_release_record(self) -> None:
        self.hold("caller")
        self.hold("released", "released builder")
        self.releasing("released")
        refusal = hold_applies.hold_applies()
        self.assertIn("released builder", refusal)
        self.assert_cli(0, refusal, in_process=True)

    def test_unreadable_state(self) -> None:
        self.unreadable()
        with self.assertRaises(hold_applies.HoldStateReadError):
            _ = hold_applies.hold_applies()
        self.assert_cli(2)

    def test_unreadable_release_state_does_not_change_sole_holder_admission(self) -> None:
        self.hold("caller")
        release = self.root / "release"
        release.mkdir()
        _ = (release / "current").write_text("missing-cycle\n")
        self.assert_cli(1, in_process=True)

    def test_uses_wait_local_decision(self) -> None:
        self.hold()
        with mock.patch.object(build_targets, "caller_waits_on_hold", return_value=False) as waits:
            self.assertEqual(hold_applies.hold_applies(), "")
            waits.assert_called_once_with(build_hold.home_holds(self.holders), self.holders)

    def test_main_returns_diagnostic(self) -> None:
        self.unreadable()
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(hold_applies.main(), 2)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("cannot be read", errors.getvalue())


if __name__ == "__main__":
    _ = unittest.main()

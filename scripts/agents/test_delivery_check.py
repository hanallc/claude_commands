"""The delivery check on a private staff record, with a replaced process lookup, ssh and cargo-courier."""
from __future__ import annotations

import hashlib
import io
import os
import subprocess
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import override
from unittest.mock import patch

from scripts.agents import delivery_check, shutdown
from scripts.herdr import herdr
from scripts.lib import file_lock, peer_reach
from scripts.production import staff
from scripts.production.staff_test_support import StaffTestCase, fixture_member

CLAUDE = staff.Duty.CLAUDE_DELIVERY
CODEX = staff.Duty.CODEX_DELIVERY
CLAUDE_PASS = f"Claude: ready. claude-unit holds {CLAUDE} with generation 1."
CODEX_PASS = f"Codex: ready. codex-unit holds {CODEX} with generation 1."
PID = 4242
OLD_RECORD: peer_reach.Reply = (0, "0123  staff.json\n", "")


class DeliveryCheckTests(StaffTestCase):
    runner: staff.StaffId = staff.StaffId("")
    claude: staff.StaffId = staff.StaffId("")
    codex: staff.StaffId = staff.StaffId("")
    observed: dict[str, herdr.LiveConversation | herdr.StoppedConversation | herdr.UnknownConversation] = {}
    courier: Path = Path()
    courier_log: Path = Path()
    mac: list[peer_reach.Reply | Exception] = []
    mac_reads: int = 0
    during_mac_read: Callable[[], object] = lambda: None

    @override
    def setUp(self) -> None:
        super().setUp()
        self.assertTrue(staff.record_path().is_relative_to(self.root))
        _ = self.enterContext(patch.object(herdr, "read_conversation", self.read_conversation))
        _ = self.enterContext(patch.object(peer_reach, "run", self.read_mac))
        _ = self.enterContext(patch.object(delivery_check, "MAC_COPY_START_SECONDS", 0))
        # The replaced cargo-courier can start slowly on a machine with a high load.
        _ = self.enterContext(patch.object(delivery_check, "LISTENER_SECONDS", 60))
        self.runner = fixture_member("showrunner", name="runner").id
        self.claude = self.unit("claude-unit", self.runner, ".claude3", CLAUDE)
        self.codex = self.unit("codex-unit", self.runner, ".codex2", CODEX)
        self.observed = {"claude": herdr.LiveConversation("claude", (PID,)), "codex": herdr.LiveConversation("codex", (PID + 1,))}
        self.mac, self.mac_reads, self.during_mac_read = [], 0, lambda: None
        # This folder is the first one in the PATH of the test.
        self.courier, self.courier_log = self.root / "bin/cargo-courier", self.root / "courier.log"
        self.install("exit 0")

    def unit(self, name: str, parent: staff.StaffId, home: str, duty: staff.Duty | None = None) -> staff.StaffId:
        row = fixture_member("unit", name=name, parent=parent)
        _ = staff.set_home(row.id, staff.SessionHome(self.root / home))
        if duty is not None:
            _ = staff.move_duty(duty, row.id)
        return row.id

    def read_conversation(self, _session: str, family: str) -> object:
        return self.observed[family]

    def read_mac(self, host: str, command: list[str], _call: object) -> peer_reach.Reply:
        """Give the next answer of the Mac. Without one, the Mac has the local record."""
        self.assertEqual((host, command), ("mac", [delivery_check.MAC_DIGEST]))
        self.mac_reads += 1
        answer = self.mac.pop(0) if self.mac else (
            0, f"{hashlib.sha256(staff.record_path().read_bytes()).hexdigest()}  staff.json\n", "")
        _ = self.during_mac_read()
        if isinstance(answer, Exception):
            raise answer
        return answer

    def install(self, end: str) -> None:
        """Replace cargo-courier with a script that logs its arguments."""
        _ = self.courier.write_text(f'#!/bin/sh\necho "$*" >> "{self.courier_log}"\n{end}\n')
        self.courier.chmod(0o700)

    def change_record(self, old: str, new: str) -> None:
        path = staff.record_path()
        before = path.read_text()
        self.assertIn(old, before)
        _ = path.write_text(before.replace(old, new))

    def check(self) -> tuple[int, list[str]]:
        before = self.staff_state()
        with redirect_stdout(io.StringIO()) as output:
            code = delivery_check.check()
        self.assertEqual(self.staff_state(), before)
        return code, output.getvalue().splitlines()

    def assert_claude_fault(self, text: str) -> None:
        """Codex passes, so a fault of Claude stays on its own line."""
        self.assertEqual(self.check(), (1, [f"Claude: not ready. {text}", CODEX_PASS]))

    def test_both_families_pass_with_one_read_of_the_mac(self) -> None:
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(shutdown.main(["delivery", "check"]), 0)
        self.assertEqual(output.getvalue(), f"{CLAUDE_PASS}\n{CODEX_PASS}\n")
        self.assertEqual(self.mac_reads, 1)
        session = staff.require_duty_holder(staff.snapshot(), CLAUDE).current_session
        # One line: the Codex holder starts no such command.
        self.assertEqual(self.courier_log.read_text(), f"listen --check --session {session}\n")

    def test_the_check_runs_only_on_natedev(self) -> None:
        with patch.object(staff, "is_owner", return_value=False), redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(shutdown.main(["delivery", "check"]), 2)
        self.assertEqual(errors.getvalue(), "shutdown: StaffRefused: Run agents delivery check on natedev, "
                         + "which owns the staff record.\n")

    def test_no_holder(self) -> None:
        self.change_record(f'"{CLAUDE}"', f'"{staff.Duty.SIMPLIFY_REPORTS}"')
        self.assert_claude_fault(f"No staff row holds {CLAUDE}. Run: agents duty move {CLAUDE} --to STAFF")

    def test_two_holders(self) -> None:
        """The staff reader refuses the full record, so no family gets a line."""
        self.change_record(f'"{CODEX}"', f'"{CODEX}", "{CLAUDE}"')
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(shutdown.main(["delivery", "check"]), 2)
        self.assertEqual(output.getvalue(), "")
        self.assertRegex(errors.getvalue(), f"^shutdown: {CLAUDE}: several current staff rows hold the duty: ")

    def test_a_holder_without_the_family_of_the_duty(self) -> None:
        home = str(self.root / ".claude3")
        for other, reason in ((".codex3", "claude-unit runs on Codex"), ("other", "The family of claude-unit is unknown")):
            with self.subTest(home=other):
                self.change_record(home, str(self.root / other))
                self.assert_claude_fault(f"{reason}. {CLAUDE} needs a unit on Claude. Run: agents duty move {CLAUDE} --to STAFF")
                self.change_record(str(self.root / other), home)

    def test_an_exited_holder(self) -> None:
        _ = staff.exit(self.claude, "fixture")
        self.assert_claude_fault(f"claude-unit has exited. Run: agents resume {self.claude}")

    def test_a_holder_with_a_removed_worktree(self) -> None:
        # The staff writer refuses to remove the worktree of a holder, so only the record can have this state.
        self.change_record(f'"id": "{self.claude}"', f'"id": "{self.claude}", "worktree": '
                           + f'{{"machine": "natedev", "path": "{self.root / "gone"}", "state": "removed"}}')
        self.assert_claude_fault(f"The worktree of claude-unit is removed. Run: agents duty move {CLAUDE} --to STAFF")

    def test_a_session_without_a_proved_live_process(self) -> None:
        stopped = f"The session of claude-unit has no live process on natedev. Run: agents resume {self.claude}"
        for observed, text in (
            (herdr.StoppedConversation(), stopped),
            (herdr.UnknownConversation("no process\nlist"), "The live process of claude-unit is not known: no process list."),
        ):
            with self.subTest(observed=observed):
                self.observed["claude"] = observed
                self.assert_claude_fault(text)

    def test_a_codex_thread_in_the_daemon_is_live(self) -> None:
        self.observed["codex"] = herdr.LiveConversation("codex", ())
        self.assertEqual(self.check(), (0, [CLAUDE_PASS, CODEX_PASS]))

    def test_a_lookup_that_fails_is_a_fault(self) -> None:
        with patch.object(herdr, "read_conversation", side_effect=OSError("no answer")):
            self.assertEqual(self.check(), (1, [
                "Claude: not ready. The live process of claude-unit is not known: no answer.",
                "Codex: not ready. The live process of codex-unit is not known: no answer."]))
        self.assertEqual(self.mac_reads, 0)

    def test_a_holder_without_a_generation(self) -> None:
        path = staff.record_path()
        _ = path.write_text(path.read_text().replace('"delivery_generation": 1', '"old_generation": 1', 1))
        code, lines = self.check()
        faults = [line for line in lines if "not ready" in line]
        self.assertEqual((code, len(faults)), (1, 1))
        self.assertRegex(faults[0], "The staff record has no generation for (claude|codex)-unit. Run: agents duty move ")

    def test_cargo_courier_does_not_prove_the_listener(self) -> None:
        for end, text in (
            ("printf 'a settings fault\\nno `listen` process runs\\n' >&2; exit 3", "usable: no `listen` process runs."),
            ("exit 3", "usable: no reason."),
            ("echo 'cargo-courier listen: unknown option `--check`' >&2; exit 2",
             "proved: cargo-courier ended with code 2: cargo-courier listen: unknown option `--check`."),
            ("exit 1", "proved: cargo-courier ended with code 1: no reason."),
        ):
            with self.subTest(end=end):
                self.install(end)
                self.assert_claude_fault(f"The listener of claude-unit is not {text}")

    def test_a_cargo_courier_that_does_not_end(self) -> None:
        self.install("exec sleep 30")
        with patch.object(delivery_check, "LISTENER_SECONDS", 0.05):
            self.assert_claude_fault("The listener of claude-unit is not proved: cargo-courier did not end in 0.05 s.")

    def test_an_absent_cargo_courier(self) -> None:
        self.courier.unlink()
        # A cargo-courier of this machine must not run. The search uses the PATH and the home.
        self.assertTrue(Path.home().is_relative_to(self.root), Path.home())
        with patch.dict(os.environ, {"PATH": str(self.courier.parent)}):
            self.assert_claude_fault("The listener of claude-unit is not proved: "
                                     + "cargo-courier is not found in PATH, ~/.local/bin or ~/.cargo/bin.")

    def test_a_mac_fault_fails_both_families(self) -> None:
        answers: tuple[tuple[peer_reach.Reply | Exception, int, str], ...] = (
            (OLD_RECORD, 2, "The staff record on the Mac differs from the record on natedev. "
             + "The next change of the staff record copies it to the Mac."),
            ((255, "", "ssh: no route\n"), 1, "The Mac did not answer: ssh: no route."),
            ((1, "", "no such file\n"), 1, "The Mac did not read its staff record: no such file."),
            (subprocess.TimeoutExpired("ssh", 120), 1, "The Mac did not answer in 120 s."),
        )
        for answer, reads, text in answers:
            with self.subTest(text=text):
                self.mac, self.mac_reads = [answer] * reads, 0
                self.assertEqual(self.check(), (1, [f"Claude: not ready. {text}", f"Codex: not ready. {text}"]))
                self.assertEqual(self.mac_reads, reads)

    def test_a_copy_that_ends_after_the_first_comparison_passes(self) -> None:
        self.mac = [OLD_RECORD]
        self.assertEqual(self.check(), (0, [CLAUDE_PASS, CODEX_PASS]))
        self.assertEqual(self.mac_reads, 2)

    def test_a_new_holder_during_the_check_is_a_fault(self) -> None:
        spare = self.unit("spare", self.runner, ".claude4")
        changes: tuple[tuple[Callable[[], object], tuple[int, str]], ...] = (
            (lambda: staff.rename(spare, "renamed"), (0, CLAUDE_PASS)),
            (lambda: staff.move_duty(CLAUDE, spare),
             (1, "Claude: not ready. The staff record changed during the check. Run: agents delivery check")),
        )
        for change, (code, line) in changes:
            with self.subTest(line=line), redirect_stdout(io.StringIO()) as output:
                self.during_mac_read = change
                self.assertEqual(delivery_check.check(), code)
                self.assertEqual(output.getvalue().splitlines(), [line, CODEX_PASS])

    def test_a_copy_that_does_not_end_is_a_fault(self) -> None:
        with (file_lock.exclusive_within(staff.record_path().with_name(staff.MAC_COPY_LOCK), 0),
              patch.object(delivery_check, "MAC_COPY_WAIT_SECONDS", 0)):
            code, lines = self.check()
        text = "The copy of the staff record to the Mac did not end in 0 s."
        self.assertEqual((code, lines), (1, [f"Claude: not ready. {text}", f"Codex: not ready. {text}"]))
        self.assertEqual(self.mac_reads, 0)

"""The delivery check on a private staff record, with replaced process lookup and ssh."""
from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import subprocess
from collections.abc import Callable
from contextlib import AbstractContextManager, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import cast, override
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
    listener: int = -1
    mac: list[peer_reach.Reply | Exception] = []
    mac_reads: int = 0
    during_mac_read: Callable[[], object] = lambda: None

    @override
    def setUp(self) -> None:
        super().setUp()
        self.assertTrue(staff.record_path().is_relative_to(self.root))
        _ = self.enterContext(cast(AbstractContextManager[object], patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": str(self.root / "run")})))
        _ = self.enterContext(patch.object(herdr, "read_conversation", self.read_conversation))
        _ = self.enterContext(patch.object(peer_reach, "run", self.read_mac))
        _ = self.enterContext(patch.object(delivery_check, "MAC_COPY_START_SECONDS", 0))
        self.runner = fixture_member("showrunner", name="runner").id
        self.claude = self.unit("claude-unit", self.runner, ".claude3", CLAUDE)
        self.codex = self.unit("codex-unit", self.runner, ".codex2", CODEX)
        self.observed = {"claude": herdr.LiveConversation("claude", (PID,)), "codex": herdr.LiveConversation("codex", (PID + 1,))}
        self.mac, self.mac_reads, self.during_mac_read = [], 0, lambda: None
        self.write_endpoint()
        self.listener = os.open(delivery_check.endpoint_path(1).parent, os.O_RDONLY)
        self.addCleanup(os.close, self.listener)
        fcntl.flock(self.listener, fcntl.LOCK_EX | fcntl.LOCK_NB)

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

    def write_endpoint(self, **changes: object) -> None:
        row = staff.require_duty_holder(staff.snapshot(), CLAUDE)
        path = delivery_check.endpoint_path(1)
        path.parent.mkdir(parents=True, exist_ok=True)
        fields = {"generation": 1, "session": row.current_session, "pid": PID, "start": "77", "wake_socket": "/fixture/wake"}
        _ = path.write_text(json.dumps({**fields, **changes}))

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

    def test_the_check_runs_only_on_natedev(self) -> None:
        with patch.object(staff, "is_owner", return_value=False), redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(shutdown.main(["delivery", "check"]), 2)
        self.assertEqual(errors.getvalue(), "shutdown: StaffRefused: Run agents delivery check on natedev, "
                         + "which owns the staff record.\n")

    def test_no_holder(self) -> None:
        self.change_record(f'"{CLAUDE}"', f'"{staff.Duty.SIMPLIFY_REPORTS}"')
        self.assert_claude_fault(f"No staff row holds {CLAUDE}. Run: agents duty move {CLAUDE} --to STAFF")

    def test_two_holders(self) -> None:
        self.change_record(f'"{CODEX}"', f'"{CODEX}", "{CLAUDE}"')
        code, lines = self.check()
        self.assertEqual((code, lines[1]), (1, CODEX_PASS))
        self.assertRegex(lines[0], f"^Claude: not ready. {CLAUDE}: several current staff rows hold the duty: ")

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
        _ = staff.set_worktree(self.claude, staff.RemovedWorktree("natedev", self.root / "gone"), expected=staff.WorktreeUnfilled())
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

    def test_no_endpoint_for_the_generation(self) -> None:
        delivery_check.endpoint_path(1).unlink()
        self.assert_claude_fault("claude-unit has no endpoint for generation 1.")

    def test_a_correct_endpoint_without_a_listen_process(self) -> None:
        fcntl.flock(self.listener, fcntl.LOCK_UN)
        self.assert_claude_fault("No cargo-courier listen process runs for generation 1 of claude-unit.")
        # The check releases its own lock.
        fcntl.flock(self.listener, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_an_endpoint_that_does_not_name_the_live_holder(self) -> None:
        name = "The endpoint of claude-unit for generation 1"
        changes: tuple[tuple[dict[str, object], str], ...] = (
            ({"generation": 2}, "names generation 2"),
            ({"session": "another"}, "names another session"),
            ({"pid": PID + 1}, "names another process than the live Claude process"),
            ({"pid": True}, "has a wrong form"),
            ({"start": 77}, "has a wrong form"),
            ({"more": 1}, "has a wrong form"),
        )
        for change, text in changes:
            with self.subTest(change=change):
                self.write_endpoint(**change)
                self.assert_claude_fault(f"{name} {text}.")
        _ = delivery_check.endpoint_path(1).write_text("[")
        self.assert_claude_fault(f"{name} has a wrong form.")

    def test_the_run_root_follows_cargo_courier(self) -> None:
        end = Path("claude/7/endpoint.json")
        for changes, root in (
            ({"XDG_RUNTIME_DIR": "/run/user/1", "XDG_STATE_HOME": "/state"}, Path("/run/user/1/cargo-courier")),
            ({"XDG_RUNTIME_DIR": "", "XDG_STATE_HOME": "/state"}, Path("/state/cargo-courier/run")),
            ({"XDG_RUNTIME_DIR": "relative", "XDG_STATE_HOME": ""}, Path.home() / ".local/state/cargo-courier/run"),
        ):
            with self.subTest(changes=changes), patch.dict(os.environ, changes):
                self.assertEqual(delivery_check.endpoint_path(7), root / end)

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

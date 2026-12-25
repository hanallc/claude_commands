"""The two delivery duties and the generation number of their holder, on a private staff record."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import redirect_stderr
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import override
from unittest.mock import patch

from scripts.lib import atomic_file, build_folders
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import courier_index, staff
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id

CLAUDE = staff.Duty.CLAUDE_DELIVERY
CODEX = staff.Duty.CODEX_DELIVERY


class DeliveryDutyTests(StaffTestCase):
    def unit(self, name: str, home: str = "") -> staff.StaffRow:
        """Add a unit. Without a home, its family has no proof."""
        parent = fixture_member("showrunner", name="runner")
        row = fixture_member("unit", name=name, parent=parent.id)
        return staff.set_home(row.id, staff.SessionHome(self.root / home)) if home else row

    def holder(self, duty: staff.Duty = CLAUDE) -> staff.StaffRow:
        return staff.require_duty_holder(staff.snapshot(), duty)

    def assert_refused(self, duty: staff.Duty, to: str, text: str) -> None:
        before = self.staff_state()
        with self.assertRaises(staff.StaffRefused) as refusal:
            _ = staff.move_duty(duty, to)
        self.assertEqual(str(refusal.exception), text)
        self.assertEqual(self.staff_state(), before)

    def test_only_a_unit_of_the_proved_family_takes_a_delivery_duty(self) -> None:
        claude, codex = self.unit("claude-unit", ".claude3"), self.unit("codex-unit", ".codex2")
        unknown = self.unit("unknown-unit")
        runner = fixture_member("showrunner", name="runner")
        producer = fixture_member("producer", name="producer")
        self.assert_refused(CLAUDE, codex.id, "codex-unit runs on Codex. claude-delivery needs a unit on Claude.")
        self.assert_refused(CODEX, claude.id, "claude-unit runs on Claude. codex-delivery needs a unit on Codex.")
        self.assert_refused(CLAUDE, unknown.id, "The family of unknown-unit is unknown. claude-delivery needs a unit on Claude.")
        for row in (runner, producer):
            self.assert_refused(CLAUDE, row.id, f"{row.id}: choose an active unit by staff ID or unique name")
        for row in (claude, codex, unknown, runner, producer):
            with self.subTest(member=row.name):
                self.assertEqual(staff.can_take_duty(row, (CLAUDE,)), row == claude)
                self.assertEqual(staff.can_take_duty(row, (CODEX,)), row == codex)
                self.assertFalse(staff.can_take_duty(row, (CLAUDE, CODEX)))
                self.assertFalse(staff.can_take_duty(row, (CLAUDE, staff.Duty.SAMPLE_ALERT_MESSAGE_AGENT)))
        self.assertEqual(staff.move_duty(CLAUDE, claude.name), staff.DutyMove("none", claude.name))
        self.assertEqual(staff.move_duty(CODEX, codex.id), staff.DutyMove("none", codex.name))
        self.assertEqual((self.holder().id, self.holder(CODEX).id), (claude.id, codex.id))

    def test_only_the_holder_has_a_generation_and_a_move_makes_it_grow(self) -> None:
        first, second = self.unit("first", ".claude3"), self.unit("second", ".claude4")
        self.assertNotIn("delivery_generation", first.to_json())
        for number, unit in enumerate((first, second, first), start=1):
            _ = staff.move_duty(CLAUDE, unit.id)
            self.assertEqual([(row.id, row.to_json()["delivery_generation"]) for row in staff.snapshot().rows
                              if "delivery_generation" in row.to_json()], [(unit.id, number)])
        before = self.staff_state()
        _ = staff.move_duty(CLAUDE, first.id)
        self.assertEqual(self.staff_state(), before)

    def test_retirement_moves_the_duty_and_leaves_the_expected_row(self) -> None:
        old, new = self.unit("old", ".claude3"), self.unit("new", ".claude4")
        codex = self.unit("codex-unit", ".codex2")
        _ = staff.move_duty(CLAUDE, old.id)
        held = self.holder()
        with self.assertRaises(staff.StaffRefused) as refusal:
            _ = staff.hand_over_retirement_duties(staff.snapshot(), held)
        self.assertIn(new.id, str(refusal.exception))
        self.assertNotIn(codex.id, str(refusal.exception))
        self.assertTrue(staff.hand_over_retirement_duties(staff.snapshot(), held, (new.id,)))
        self.assertEqual((self.holder().id, self.holder().delivery_generation), (new.id, 2))
        self.assertEqual(staff.snapshot().by_id(old.id), staff.without_duties(held))

    def test_retirement_gives_each_duty_to_a_member_that_can_hold_it(self) -> None:
        old, new = self.unit("old", ".claude3"), self.unit("new", ".claude4")
        codex = self.unit("codex-unit", ".codex2")
        runner = staff.snapshot().by_id(old.id)
        assert runner is not None and isinstance(runner.parent, staff.ReportsTo)
        alert, cleaner = staff.Duty.SAMPLE_ALERT_MESSAGE_AGENT, staff.Duty.SCRATCH_FOLDER_CLEANER
        for duty in (CLAUDE, cleaner):
            _ = staff.move_duty(duty, old.id)
        held = replace(self.holder(), duties=(CLAUDE, alert))
        with self.assertRaises(staff.StaffRefused) as refusal:
            _ = staff.hand_over_retirement_duties(staff.snapshot(), held)
        self.assertEqual(str(refusal.exception), (
            f"old holds {CLAUDE}, {alert}. Eligible staff for {CLAUDE} are unit runner/new ({new.id}). "
            f"Eligible staff for {alert} are showrunner runner ({runner.parent.id}). "
            f"Run agents retire {old.id} --duty-to {CLAUDE}={new.id} --duty-to {alert}={runner.parent.id}."))
        held = self.holder()
        before = self.staff_state()
        refused = (
            ((f"{CODEX}={codex.id}",), f"{CODEX}={codex.id}: choose one of these duties: {CLAUDE}, {cleaner}"),
            ((new.id, codex.id), f"{codex.id}: give one staff member for each duty"),
            ((f"{cleaner}={new.id}", f"{CLAUDE}={codex.id}"), f"codex-unit runs on Codex. {CLAUDE} needs a unit on Claude."),
            ((f"{cleaner}={new.id}", f"{CLAUDE}={old.id}"), f"{old.id}: choose another staff member to take the duty"),
            ((f"{cleaner}={codex.id}",), f"old holds {CLAUDE}, {cleaner}. Eligible staff are unit runner/new ({new.id}). "
             + f"Run agents retire {old.id} --duty-to {cleaner}={codex.id} --duty-to {new.id}."),
        )
        for choices, text in refused:
            with self.subTest(choices=choices), self.assertRaises(staff.StaffRefused) as refusal:
                _ = staff.hand_over_retirement_duties(staff.snapshot(), held, choices)
            self.assertEqual(str(refusal.exception), text)
            self.assertEqual(self.staff_state(), before)
        self.assertTrue(staff.hand_over_retirement_duties(staff.snapshot(), held, (new.id, f"{cleaner}={codex.id}")))
        self.assertEqual((self.holder().id, self.holder(cleaner).id), (new.id, codex.id))
        self.assertEqual(staff.snapshot().by_id(old.id), staff.without_duties(held))

    def test_a_rename_and_a_new_parent_keep_the_mailbox_of_the_holder(self) -> None:
        unit = self.unit("courier", ".claude3")
        _ = staff.move_duty(CLAUDE, unit.id)
        path = staff.record_path()
        _ = path.write_text(path.read_text().replace('"delivery_generation": 1', '"delivery_generation": 1, "mailbox": "cargo-courier"'))
        other = fixture_member("showrunner", name="other")
        for change in (lambda: staff.rename(unit.id, "renamed"), lambda: staff.move(unit.id, staff.ReportsTo(other.id))):
            changed = change()
            self.assertEqual((changed.id, changed.duties, changed.delivery_generation, changed.to_json()["mailbox"]),
                             (unit.id, (CLAUDE,), 1, "cargo-courier"))
            self.assertEqual(self.holder(), changed)

    def test_only_a_change_of_the_owner_facts_makes_the_generation_grow(self) -> None:
        unit = self.unit("courier", ".claude3")
        _ = staff.move_duty(CLAUDE, unit.id)
        other = fixture_member("showrunner", name="other")
        checkout = staff.PresentWorktree("natedev", self.root / "checkout")
        elsewhere = staff.PresentWorktree("mac", self.root / "checkout")
        session = staff.native_id(fixture_runtime_id("courier-next"))
        steps: tuple[tuple[str, int, Callable[[], staff.StaffRow]], ...] = (
            ("rename", 0, lambda: staff.rename(unit.id, "renamed")),
            ("parent", 0, lambda: staff.move(unit.id, staff.ReportsTo(other.id))),
            ("pause", 0, lambda: staff.pause(unit.id, "fixture")),
            ("resume", 0, lambda: staff.resume(unit.id)),
            ("machine", 1, lambda: staff.set_worktree(unit.id, checkout, expected=staff.WorktreeUnfilled())),
            ("other machine", 1, lambda: staff.set_worktree(unit.id, elsewhere, expected=checkout)),
            ("session", 1, lambda: staff.update_current_session(unit.current_session, session)),
            ("account home", 1, lambda: staff.set_home(unit.id, staff.SessionHome(self.root / ".claude5"))),
            ("same home", 0, lambda: staff.set_home(unit.id, staff.SessionHome(self.root / ".claude5"))),
            ("exit", 1, lambda: staff.exit(unit.id, "fixture")),
            ("start", 1, lambda: staff.resume(unit.id)),
        )
        expected = 1
        for name, growth, change in steps:
            with self.subTest(change=name):
                returned = change()
                expected += growth
                self.assertEqual(self.holder().delivery_generation, expected)
                self.assertEqual(returned.delivery_generation, expected)

    def test_no_staff_write_moves_a_holder_to_another_family(self) -> None:
        unit, free = self.unit("courier", ".claude3"), self.unit("free", ".claude4")
        _ = staff.move_duty(CLAUDE, unit.id)
        at = datetime.now(timezone.utc)
        codex_home = staff.SessionHome(self.root / ".codex2")
        target = staff.native_id(fixture_runtime_id("courier-codex"))
        fenced = staff.fence_switch_owner(staff.record_switch_source(self.holder(), "claude", "natedev", started_at=at))
        proof = staff.NativeOwnerStart("codex", "natedev", at + timedelta(seconds=1))
        before = self.staff_state()
        with self.assertRaises(staff.StaffRefused) as refusal:
            _ = staff.publish_switch_owner(fenced, target, proof, home=codex_home)
        self.assertEqual(str(refusal.exception), "courier delivers mail for Claude. Choose a Claude model, "
                         + "or move the duty first: agents duty move claude-delivery --to STAFF.")
        self.assertEqual(self.staff_state(), before)
        _ = staff.move_duty(CLAUDE, free.id)
        fenced = staff.without_duties(fenced)
        self.assertEqual(staff.publish_switch_owner(fenced, target, proof, home=codex_home).home, codex_home)
        changes: tuple[tuple[str, Callable[[], staff.StaffRow]], ...] = (
            ("home", lambda: staff.set_home(free.id, codex_home)),
            ("unknown home", lambda: staff.set_home(free.id, staff.SessionHome(self.root / "other"))),
            ("session", lambda: staff.update_current_session(
                free.current_session, staff.native_id(fixture_runtime_id("free-codex")), home=codex_home)),
        )
        for name, change in changes:
            before = self.staff_state()
            with self.subTest(change=name), self.assertRaisesRegex(staff.StaffRefused, "^free delivers mail for Claude"):
                _ = change()
            self.assertEqual(self.staff_state(), before)

    def test_an_earlier_family_fault_does_not_stop_other_staff_writes(self) -> None:
        unit, other = self.unit("courier", ".claude3"), self.unit("other")
        _ = staff.move_duty(CLAUDE, unit.id)
        path = staff.record_path()
        for wrong in (".codex2", "unknown"):
            with self.subTest(home=wrong):
                _ = path.write_text(path.read_text().replace(str(self.root / ".claude3"), str(self.root / wrong)))
                self.assertEqual(staff.rename(other.id, f"other-{wrong}").name, f"other-{wrong}")
                self.assertEqual(staff.rename(unit.id, f"courier-{wrong}").name, f"courier-{wrong}")
                self.assertEqual(staff.set_home(unit.id, staff.SessionHome(self.root / ".claude3")).id, unit.id)

    def test_an_unknown_family_is_also_a_change_of_family(self) -> None:
        unit = self.unit("courier", ".claude3")
        _ = staff.move_duty(CLAUDE, unit.id)
        for family, locked in (("claude", False), ("codex", True), ("assigned", True)):
            with self.subTest(family=family):
                self.assertEqual(bool(staff.delivery_locks(self.holder(), leaving_for=family)), locked)

    def test_a_saved_generation_must_be_an_integer_of_one_or_more(self) -> None:
        unit = self.unit("courier", ".claude3")
        _ = staff.move_duty(CLAUDE, unit.id)
        raw = self.holder().to_json()
        self.assertEqual(staff.StaffRow.from_json(raw), self.holder())
        for wrong in ("1", 0, -1, 1.0, True, None):
            with self.subTest(value=wrong), self.assertRaisesRegex(staff.StaffUnreadable, "delivery_generation must be"):
                _ = staff.StaffRow.from_json({**raw, "delivery_generation": wrong})

    def test_each_staff_call_builds_the_courier_index_and_a_failure_keeps_the_write(self) -> None:
        with patch.object(shutil, "which", side_effect=AssertionError("A private record started cargo-courier.")):
            _ = self.unit("private")
        _ = os.environ.pop("STAFF_FILE")
        self.assertTrue(staff.record_path().is_relative_to(self.root), Path.home())
        _ = self.enterContext(patch.object(staff, "_copy_to_mac"))
        with patch.object(shutil, "which", return_value=None):
            unit = staff.ensure("showrunner", name="courier", runtime_id="019b3a40-4250-7000-8000-000000000001")
        tools = self.root / "courier-tools"
        index = staff.record_path().with_name("staff.index.json")
        tools.mkdir()
        program = tools / "cargo-courier"
        fault = "staff: no new cargo-courier index: "

        def rename(name: str) -> str:
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(staff.rename(unit.id, name).name, name)
            return errors.getvalue()

        def install(end: str) -> None:
            _ = program.write_text(f'#!/bin/sh\n[ "$1 $2 $3" = "staff-index build --staff" ] || exit 9\n{end}\n')
            program.chmod(0o700)

        with patch.object(shutil, "which", return_value=None):
            self.assertEqual(rename("not-installed"), "")
        self.assertFalse(index.exists())
        with patch.dict(os.environ, {"PATH": f"{tools}:{os.environ['PATH']}"}):
            install('/usr/bin/env cat "$4" > "$(dirname "$4")/staff.index.json"')
            self.assertEqual(rename("indexed"), "")
            self.assertEqual(index.read_bytes(), staff.record_path().read_bytes())
            index.unlink()
            _ = rename("indexed")
            self.assertEqual(index.read_bytes(), staff.record_path().read_bytes())
            install("echo 'bad record' >&2; exit 1")
            self.assertEqual(rename("refused"), f"{fault}bad record\n")
            # Each failure is the first one, so no notice starts and no pause applies.
            state = index.with_name(courier_index.FAULT_STATE)
            state.unlink()
            install("exec sleep 30")
            with patch.object(courier_index, "COURIER_INDEX_SECONDS", 0.05):
                self.assertIn("timed out", rename("slow"))
            state.unlink()
        with patch.object(shutil, "which", return_value=None):
            self.assertEqual(rename("lost"), f"{fault}cargo-courier is not found in PATH, ~/.local/bin or ~/.cargo/bin\n")


class CourierProgramTests(StaffTestCase):
    def test_the_search_uses_the_program_folders_of_the_home_after_the_path(self) -> None:
        # A cargo-courier of this machine must not be found.
        self.assertTrue(Path.home().is_relative_to(self.root), Path.home())
        in_path, in_local, in_cargo, elsewhere = (folder / "cargo-courier" for folder in (
            self.root / "bin", Path.home() / ".local/bin", Path.home() / ".cargo/bin", self.root / "elsewhere"))

        def install(program: Path) -> None:
            program.parent.mkdir(parents=True, exist_ok=True)
            program.touch(0o700)

        with patch.dict(os.environ, {"PATH": str(self.root / "bin")}):
            with self.assertRaises(courier_index.CourierAbsent) as absent:
                _ = courier_index.find_courier()
            self.assertEqual(str(absent.exception), "cargo-courier is not found in PATH, ~/.local/bin or ~/.cargo/bin")
            with (patch.object(courier_index, "courier_program", return_value=str(elsewhere)),
                  self.assertRaises(courier_index.CourierAbsent) as absent):
                _ = courier_index.find_courier()
            self.assertEqual(str(absent.exception), f"{elsewhere} is not found")
            # Each new program is in a folder that comes earlier in the search.
            for program in (in_cargo, in_local, in_path):
                install(program)
                self.assertEqual(courier_index.find_courier(), str(program))
            install(elsewhere)
            with patch.object(courier_index, "courier_program", return_value=str(elsewhere)):
                self.assertEqual(courier_index.find_courier(), str(elsewhere))


class CourierIndexNoticeTests(StaffTestCase):
    """Builds and notices start no process. The clock moves only by hand."""

    record: Path = Path()
    now: float = 0.0
    build_error: str = ""
    build_stops: bool = False
    builds: int = 0
    # The key and the text of each started notice.
    notices: list[tuple[str, str]] = []
    notice_error: OSError | None = None

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = os.environ.pop("STAFF_FILE")
        self.record = staff.record_path()
        self.assertTrue(self.record.is_relative_to(self.root), self.record)
        self.record.parent.mkdir(parents=True, exist_ok=True)
        self.now, self.builds, self.notices = 1_000_000.0, 0, []
        self.build_error, self.build_stops, self.notice_error = "", False, None
        _ = self.enterContext(patch.object(shutil, "which", return_value="/fixture/cargo-courier"))
        _ = self.enterContext(patch.object(time, "time", lambda: self.now))
        _ = self.enterContext(patch.object(subprocess, "run", self.build))
        _ = self.enterContext(patch.object(subprocess, "Popen", self.start_notice))

    def build(self, command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        self.assertEqual(command, ["/fixture/cargo-courier", "staff-index", "build", "--staff", str(self.record)])
        self.builds += 1
        if self.build_stops:
            raise subprocess.TimeoutExpired(command, courier_index.COURIER_INDEX_SECONDS)
        return subprocess.CompletedProcess(command, int(bool(self.build_error)), "", self.build_error)

    def start_notice(self, command: list[str], **options: object) -> None:
        self.assertTrue(options["start_new_session"])
        self.assertIn(f'"notice_at": {self.now}', self.record.with_name(courier_index.FAULT_STATE).read_text())
        if self.notice_error is not None:
            raise self.notice_error
        self.notices.append((command[-2], command[-1]))

    def refresh(self) -> str:
        with redirect_stderr(io.StringIO()) as errors:
            courier_index.refresh(self.record)
        return errors.getvalue()

    def test_a_sequence_of_failures_sends_one_notice(self) -> None:
        self.build_error = "bad\nrecord"
        counts: list[int] = []
        for _ in range(3):
            self.assertEqual(self.refresh(), "staff: no new cargo-courier index: bad record\n")
            counts.append(len(self.notices))
        self.assertEqual(counts, [0, 1, 1])
        self.assertEqual(self.notices[0][1], "cargo-courier did not build its index of the staff record 2 times in sequence. "
                         + "The last error is: bad record\ncargo-courier refuses the old index, so mail through "
                         + "cargo-courier waits until a build is good.\n"
                         + f"Run this command by hand: cargo-courier staff-index build --staff {self.record}")
        self.build_error = ""
        self.assertEqual(self.refresh(), "")
        self.assertFalse(self.record.with_name(courier_index.FAULT_STATE).exists())
        self.now += 1
        self.build_error = "bad again"
        for _ in range(2):
            _ = self.refresh()
        first, second = self.notices
        self.assertNotEqual(first[0], second[0])

    def test_a_later_failure_starts_the_notice_again_with_the_same_key(self) -> None:
        self.build_error = "bad record"
        for _ in range(2):
            _ = self.refresh()
        self.now += courier_index.NOTICE_PAUSE_SECONDS - 1
        _ = self.refresh()
        self.assertEqual(len(self.notices), 1)
        self.now += 1
        _ = self.refresh()
        first, second = self.notices
        self.assertEqual(first[0], second[0])

    def test_a_good_build_is_no_failure_when_the_old_state_stays(self) -> None:
        self.build_error = "bad record"
        _ = self.refresh()
        state = self.record.with_name(courier_index.FAULT_STATE)
        before, self.build_error = state.read_bytes(), ""
        with patch.object(Path, "unlink", side_effect=OSError("read only")):
            self.assertEqual(self.refresh(), "staff: the old failure of the cargo-courier index is not removed: read only\n")
        self.assertEqual(state.read_bytes(), before)

    def test_no_notice_starts_when_the_state_is_not_saved(self) -> None:
        self.build_error = "bad record"
        _ = self.refresh()
        with patch.object(atomic_file, "write_text_atomic", side_effect=OSError("no space")):
            self.assertIn("staff: the failure of the cargo-courier index is not saved: no space\n", self.refresh())
        self.assertEqual(self.notices, [])

    def test_a_build_at_the_time_limit_stops_the_next_builds_for_a_time(self) -> None:
        self.build_stops = True
        self.assertIn("timed out", self.refresh())
        self.now += courier_index.COURIER_INDEX_PAUSE_SECONDS - 1
        self.assertEqual((self.refresh(), self.builds, self.notices), ("", 1, []))
        self.now += 1
        self.assertIn("timed out", self.refresh())
        self.assertEqual((self.builds, len(self.notices)), (2, 1))

    def test_a_notice_that_does_not_start_is_tried_again(self) -> None:
        self.build_error, self.notice_error = "bad record", OSError("no process")
        _ = self.refresh()
        self.assertIn("staff: no notice about the cargo-courier index: no process\n", self.refresh())
        self.notice_error = None
        self.now += courier_index.NOTICE_PAUSE_SECONDS
        _ = self.refresh()
        self.assertEqual(len(self.notices), 1)

    def test_a_state_that_is_not_readable_counts_as_no_failure(self) -> None:
        self.build_error = "bad record"
        state = self.record.with_name(courier_index.FAULT_STATE)
        for wrong in ("[", "[]", '{"failures": "2"}'):
            with self.subTest(state=wrong):
                _ = state.write_text(wrong)
                _ = self.refresh()
                self.assertEqual(self.notices, [])
                self.assertIn('"failures": 1', state.read_text())

    def test_a_lost_program_is_a_failure_only_when_an_index_exists(self) -> None:
        with patch.object(shutil, "which", return_value=None):
            self.assertEqual(self.refresh(), "")
            _ = self.record.with_name(courier_index.COURIER_INDEX).write_text("{}")
            self.assertEqual(self.refresh(), "staff: no new cargo-courier index: "
                             + "cargo-courier is not found in PATH, ~/.local/bin or ~/.cargo/bin\n")

    def test_a_private_record_starts_nothing(self) -> None:
        self.build_error = "bad record"
        with patch.dict(os.environ, {"STAFF_FILE": str(self.record)}):
            for _ in range(3):
                self.assertEqual(self.refresh(), "")
        self.assertEqual((self.builds, self.notices), (0, []))
        self.assertFalse(self.record.with_name(courier_index.FAULT_STATE).exists())


class CourierIndexRecipientTests(StaffTestCase):
    def test_the_notice_process_sends_one_keyed_notice_to_the_duty_holder(self) -> None:
        """Start the saved command as a process. The private home has a stand-in for the installed send.py."""
        holder = fixture_member("producer", name="keeper")
        _ = staff.move_duty(staff.Duty.MESSAGE_OWNER_NOTICES, holder.id)
        record = self.root / "courier/staff.json"
        record.parent.mkdir()
        _ = record.with_name(courier_index.COURIER_INDEX).write_text("{}")
        commands: list[list[str]] = []

        def start(command: list[str], **_options: object) -> None:
            commands.append(command)

        with (patch.dict(os.environ), patch.object(shutil, "which", return_value=None),
              patch.object(subprocess, "Popen", start)):
            del os.environ["STAFF_FILE"]
            for _ in range(2):
                courier_index.refresh(record)
        (_, _, key, message), = commands
        self.assertTrue(key.startswith("courier-index:"))
        self.assertTrue(Path.home().is_relative_to(self.root) and staff.record_path().is_relative_to(self.root))
        sender = Path.home() / ".claude/scripts/message/send.py"
        sender.parent.mkdir(parents=True)
        _ = sender.write_text("import json, pathlib, sys\n"
                              + "_ = pathlib.Path(__file__).with_name('sent.json').write_text("
                              + "json.dumps([*sys.argv[1:], sys.stdin.read()]))\nprint('SENT: ok')\n")
        # With a run marker, the process selects send.py of this checkout. TEST_SENDER_GUARD makes that program refuse.
        markers = (build_folders.GATE_MODULE_FOLDER_ENV, build_folders.GATE_MODULE_TEMP_DIR, build_folders.TEST_RUN_FOLDER_ENV)
        refused = self.root / "refused"
        environment = {name: value for name, value in os.environ.items() if name not in markers}
        done = subprocess.run(commands[0], env={**environment, "TEST_SENDER_GUARD": str(refused)}, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual((done.returncode, done.stderr, refused.exists()), (0, "", False))
        self.assertEqual(json.loads(sender.with_name("sent.json").read_text()), [
            "--to", f"staff:{holder.id}", "--from", "courier_index_notice", "--key", key, "--once-per-key", message])

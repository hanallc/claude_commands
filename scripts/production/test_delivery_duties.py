"""The two delivery duties and the generation number of their holder, on a private staff record."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext, redirect_stderr
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import fcntl
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from types import SimpleNamespace
from typing import cast, override
from unittest.mock import patch

from scripts.lib import atomic_file, boot_identity, build_folders, conf, showrunner_state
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
            with (patch.object(courier_index, "COURIER_PROGRAM", str(elsewhere)),
                  self.assertRaises(courier_index.CourierAbsent) as absent):
                _ = courier_index.find_courier()
            self.assertEqual(str(absent.exception), f"{elsewhere} is not found")
            # Each new program is in a folder that comes earlier in the search.
            for program in (in_cargo, in_local, in_path):
                install(program)
                self.assertEqual(courier_index.find_courier(), str(program))
            install(elsewhere)
            with patch.object(courier_index, "COURIER_PROGRAM", str(elsewhere)):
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

    def test_the_scan_builds_a_failed_index_again(self) -> None:
        state = self.record.with_name(courier_index.FAULT_STATE)
        _ = self.record.write_text('{"schema": 2, "rows": []}')
        staff.check_courier_work()
        self.assertEqual(self.builds, 0)
        self.build_error = "bad record"
        _ = self.refresh()
        with self.record.with_name("staff.json.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            staff.check_courier_work()
        self.assertEqual((self.builds, self.notices), (1, []))
        with redirect_stderr(io.StringIO()):
            staff.check_courier_work()
        self.assertEqual((self.builds, len(self.notices)), (2, 1))
        self.build_error = ""
        staff.check_courier_work()
        self.assertEqual((self.builds, state.exists()), (3, False))

    def test_the_scan_builds_an_index_older_than_the_record_one_time(self) -> None:
        index = self.record.with_name(courier_index.COURIER_INDEX)
        _ = self.record.write_text('{"schema": 2, "rows": []}')
        _ = index.write_text("{}")
        os.utime(self.record, (200, 200))
        os.utime(index, (199, 199))
        run = subprocess.run

        def build(*arguments: object, **options: object) -> object:
            os.utime(index, (200, 200))
            return cast(Callable[..., object], run)(*arguments, **options)

        with patch.object(subprocess, "run", build):
            staff.check_courier_work()
            staff.check_courier_work()
        self.assertEqual(self.builds, 1)

    def test_only_a_notice_that_ends_with_0_in_time_counts_as_sent(self) -> None:
        def end(code: int | None) -> Callable[[float], int]:
            def wait(limit: float) -> int:
                if code is None:
                    raise subprocess.TimeoutExpired("notice", limit)
                return code
            return wait

        for code, is_sent in ((0, True), (1, False), (None, False)):
            with self.subTest(code=code):
                notice = cast("subprocess.Popen[bytes]", cast(object, SimpleNamespace(wait=end(code))))
                self.assertEqual(courier_index.ends_well(notice, 0.0), is_sent)
        self.assertFalse(courier_index.ends_well(None, 0.0))

    def test_a_machine_without_the_program_and_the_index_keeps_no_failure(self) -> None:
        self.build_error = "bad record"
        _ = self.refresh()
        with patch.object(shutil, "which", return_value=None):
            self.assertEqual(self.refresh(), "")
        self.assertFalse(self.record.with_name(courier_index.FAULT_STATE).exists())

    def test_a_private_record_starts_nothing(self) -> None:
        self.build_error = "bad record"
        with patch.dict(os.environ, {"STAFF_FILE": str(self.record)}):
            for _ in range(3):
                self.assertEqual(self.refresh(), "")
        self.assertEqual((self.builds, self.notices), (0, []))
        self.assertFalse(self.record.with_name(courier_index.FAULT_STATE).exists())


class CourierDueTests(StaffTestCase):
    """Staff transactions start recorded commands and no process. The clock moves only by hand."""

    record: Path = Path()
    now: float = 0.0
    boot: str = "boot-1"
    # The program words of each start, and the arguments of each notice.
    starts: list[list[str]] = []
    notices: list[list[str]] = []
    start_error: OSError | None = None
    member: staff.StaffId = staff.StaffId("")

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = os.environ.pop("STAFF_FILE")
        self.record = staff.record_path()
        self.assertTrue(self.record.is_relative_to(self.root), self.record)
        self.now, self.starts, self.notices, self.start_error = 1_000_000.0, [], [], None
        for name in ("_copy_to_mac", "_recover_previous_session", "_request_unread"):
            _ = self.enterContext(patch.object(staff, name))
        _ = self.enterContext(patch.object(shutil, "which", return_value="/fixture/cargo-courier"))
        _ = self.enterContext(patch.object(time, "time", lambda: self.now))
        _ = self.enterContext(patch.object(boot_identity, "boot_identity", lambda: self.boot))
        _ = self.enterContext(patch.object(courier_index, "refresh", self.refresh))
        _ = self.enterContext(patch.object(subprocess, "Popen", self.start))
        self.member = staff.ensure("showrunner", name="courier", runtime_id="019b3a40-4250-7000-8000-000000000001").id

    def refresh(self, _record: Path) -> None:
        self.assertEqual(self.starts, [])

    def start(self, command: list[str], **options: object) -> None:
        self.assertTrue(options["start_new_session"])
        with self.record.with_name("staff.json.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if self.start_error is not None:
            raise self.start_error
        if command[1].endswith(courier_index.NOTICE_PROGRAM):
            self.notices.append(command[2:])
            return
        name = command[-1]
        due = self.due(name)
        self.assertEqual(command[:7], ["/bin/sh", "-c", courier_index.DUE_SCRIPT, "sh", str(due),
                                       due.read_text().strip() if due.exists() else "", "/fixture/cargo-courier"])
        self.starts.append(command[7:])

    def due(self, name: str) -> Path:
        return self.record.with_name(courier_index.COURIER_DUE) / name

    def change(self, edit: Callable[[staff.StaffRow], staff.StaffRow] = lambda row: row) -> list[list[str]]:
        """Return the program words that one staff transaction starts."""
        def edit_member(rows: list[staff.StaffRow]) -> None:
            index = next(index for index, row in enumerate(rows) if row.id == self.member)
            rows[index] = edit(rows[index])

        return self.transaction(edit_member)

    def transaction(self, edit: Callable[[list[staff.StaffRow]], None]) -> list[list[str]]:
        self.starts = []
        staff._transaction(edit)  # pyright: ignore[reportPrivateUsage]
        return self.starts

    def give_mailbox(self, row: staff.StaffRow, machine: str = "natedev") -> staff.StaffRow:
        return replace(row, name="with-mailbox", doc=staff.LiveDoc(machine, Path("/fixture", row.id)),
                       unknown_fields={**row.unknown_fields, "mailbox": "cargo-courier"})

    def save_boot(self) -> None:
        _ = self.record.with_name(courier_index.BOOT_STATE).write_text(self.boot)

    def mailboxes(self, family: str = "session") -> list[str]:
        """The mailbox of the current conversation and the staff mailbox, in the sequence of the starts."""
        row = staff.snapshot().by_id(self.member)
        assert row is not None
        return [f"{family}-{row.current_session}", f"staff-{self.member}"]

    def wakes(self, family: str = "session") -> list[list[str]]:
        return [["wake", "--mailbox", name] for name in self.mailboxes(family)]

    def due_files(self) -> list[str]:
        return sorted(path.name for path in self.due("").iterdir())

    def end_well(self) -> None:
        for name in self.due_files():
            self.due(name).unlink()

    def new_session(self, number: int) -> Callable[[staff.StaffRow], staff.StaffRow]:
        session = staff.native_id(f"019b3a40-4250-7000-8000-00000000001{number}")
        return lambda row: replace(row, current_session=session)

    def test_only_a_member_that_can_take_mail_again_gets_one_wake(self) -> None:
        self.save_boot()
        hold = "2026-12-25T00:00:00+00:00", "fixture", "fixture"
        paused, exited, active = staff.Paused(*hold), staff.Exited(*hold), staff.Active()
        steps: tuple[tuple[str, bool, Callable[[staff.StaffRow], staff.StaffRow]], ...] = (
            ("mailbox", True, self.give_mailbox),
            ("no change", False, lambda row: row),
            ("rename", False, lambda row: replace(row, name="renamed")),
            ("session", True, self.new_session(0)),
            ("pause", False, lambda row: replace(row, paused=paused)),
            ("session in a pause", False, self.new_session(1)),
            ("end of the pause", True, lambda row: replace(row, paused=active)),
            ("exit", False, lambda row: replace(row, exited=exited)),
            ("pause after the exit", False, lambda row: replace(row, paused=paused, exited=active)),
            ("exit after the pause", False, lambda row: replace(row, paused=active, exited=exited)),
            ("end of the exit", True, lambda row: replace(row, exited=active)),
            ("move away", False, lambda row: self.give_mailbox(row, "mac")),
            ("move here", True, self.give_mailbox),
        )
        for name, wakes, edit in steps:
            with self.subTest(change=name):
                self.assertEqual(self.change(edit), self.wakes() if wakes else [])
                if wakes:
                    self.end_well()

    def test_a_new_row_with_the_mailbox_gets_a_wake(self) -> None:
        self.save_boot()
        new = staff.StaffId("sfffffffffff")

        def add(rows: list[staff.StaffRow]) -> None:
            rows.append(self.new_session(0)(self.give_mailbox(replace(rows[0], id=new))))

        names = f"session-{self.new_session(0)(staff.snapshot().rows[0]).current_session}", f"staff-{new}"
        self.assertEqual(self.transaction(add), [["wake", "--mailbox", name] for name in names])

    def test_a_row_without_the_mailbox_or_of_another_machine_makes_no_file(self) -> None:
        self.assertEqual(self.change(self.new_session(0)), [])
        self.assertEqual(self.change(lambda row: self.give_mailbox(row, "mac")), [])
        self.assertEqual(self.change(self.new_session(1)), [])
        for name in (courier_index.COURIER_DUE, courier_index.BOOT_STATE, courier_index.COURIER_LOG):
            self.assertFalse(self.record.with_name(name).exists())

    def test_a_private_record_makes_no_file_and_no_start(self) -> None:
        with patch.dict(os.environ, {"STAFF_FILE": str(self.record)}):
            courier_index.add_wakes(self.record, self.mailboxes())
            courier_index.start_due(self.record, self.mailboxes(), self.mailboxes())
        self.assertEqual(self.starts, [])
        for name in (courier_index.COURIER_DUE, courier_index.BOOT_STATE):
            self.assertFalse(self.record.with_name(name).exists())

    def test_a_stop_after_the_commit_leaves_the_wake_for_the_next_transaction(self) -> None:
        self.save_boot()
        sync = atomic_file.sync_folder

        def fail_for_the_record(folder: Path) -> None:
            if folder == self.record.parent:
                raise OSError("no sync")
            sync(folder)

        stops = (("index build", patch.object(courier_index, "refresh", side_effect=RuntimeError("stopped")), RuntimeError),
                 ("folder sync", patch.object(atomic_file, "sync_folder", fail_for_the_record), staff.StaffUnreadable))
        _ = self.change(self.give_mailbox)
        self.end_well()
        for number, (name, stop, error) in enumerate(stops):
            with self.subTest(stop=name):
                with stop, self.assertRaises(error):
                    _ = self.change(self.new_session(number))
                self.assertEqual(self.starts, [])
                self.assertEqual(self.change(), self.wakes())
                self.end_well()

    def test_a_failed_start_keeps_the_write_and_starts_again_after_the_pause(self) -> None:
        self.save_boot()
        line = "staff: cargo-courier is not started: "
        absent = patch.object(courier_index, "find_courier", side_effect=courier_index.CourierAbsent("no program"))
        for number, error in enumerate(("no program", "no process")):
            with self.subTest(failure=error):
                self.start_error = OSError(error)
                with redirect_stderr(io.StringIO()) as errors, absent if number == 0 else nullcontext():
                    self.assertEqual(self.change(lambda row, number=number: self.new_session(number)(self.give_mailbox(row))), [])
                # The search for the program fails one time. The start of each mailbox fails by itself.
                self.assertEqual(errors.getvalue(), f"{line}{error}\n" * (number + 1))
                row, = staff.snapshot().rows
                self.assertEqual(row.current_session, self.new_session(number)(row).current_session)
                self.start_error = None
                self.now += courier_index.DUE_PAUSE_SECONDS - 1
                self.assertEqual(self.change(), [])
                self.now += 1
                self.assertEqual(self.change(), self.wakes())
                self.end_well()
                self.now += courier_index.DUE_PAUSE_SECONDS
                self.assertEqual(self.change(), [])

    def test_a_wake_that_is_not_saved_still_starts(self) -> None:
        self.save_boot()
        with (redirect_stderr(io.StringIO()) as errors,
              patch.object(atomic_file, "write_text_atomic", side_effect=OSError("no space"))):
            courier_index.add_wakes(self.record, self.mailboxes())
            courier_index.start_due(self.record, self.mailboxes(), self.mailboxes())
        self.assertEqual(self.starts, self.wakes())
        self.assertEqual(errors.getvalue(), "".join(f"staff: the wake of {name} is not saved: no space\n" for name in self.mailboxes()))

    def test_a_due_file_that_goes_away_before_the_start_is_saved_again(self) -> None:
        self.save_boot()
        due = self.due(f"staff-{self.member}")
        courier_index.add_wakes(self.record, self.mailboxes())
        due.unlink()
        courier_index.start_due(self.record, self.mailboxes(), self.mailboxes())
        self.assertEqual((self.starts, due.exists()), (self.wakes(), True))
        self.now += courier_index.DUE_PAUSE_SECONDS
        self.starts = []
        courier_index.start_due(self.record, self.mailboxes(), [])
        self.assertEqual(self.starts, self.wakes())

    def test_an_old_file_gives_no_notice_when_the_new_reason_is_not_saved(self) -> None:
        self.save_boot()
        courier_index.add_wakes(self.record, self.mailboxes())
        self.now += 3600
        with (redirect_stderr(io.StringIO()),
              patch.object(atomic_file, "write_text_atomic", side_effect=OSError("no space"))):
            courier_index.add_wakes(self.record, self.mailboxes())
            courier_index.start_due(self.record, self.mailboxes(), self.mailboxes())
        self.assertEqual((self.starts, self.notices), (self.wakes(), []))

    def test_a_member_that_returns_later_gets_no_notice_about_the_old_file(self) -> None:
        self.save_boot()
        _ = self.change(self.give_mailbox)
        _ = self.change(lambda row: self.give_mailbox(row, "mac"))
        self.assertTrue(self.due(f"staff-{self.member}").exists())
        self.now += 3600
        self.assertEqual((self.change(self.give_mailbox), self.notices), (self.wakes(), []))

    def roll_back(self) -> list[list[str]]:
        """Give the member a mailbox in cargo-courier with no owed work, and take it back."""
        self.save_boot()
        _ = self.change(self.give_mailbox)
        self.end_well()
        return self.change(lambda row: replace(row, unknown_fields={}))

    def wait_in_courier(self, mailbox: str) -> Path:
        """Save one message that waits in cargo-courier."""
        message = courier_index.pending_folder(mailbox) / "message.json"
        self.assertTrue(message.is_relative_to(self.root), message)
        message.parent.mkdir(parents=True)
        _ = message.write_text("{}")
        return message

    def resume(self) -> list[list[str]]:
        """Return the starts at the end of a pause."""
        paused = staff.Paused("2026-12-25T00:00:00+00:00", "fixture", "fixture")
        self.assertEqual(self.change(lambda row: replace(row, paused=paused)), [])
        return self.change(lambda row: replace(row, paused=staff.Active()))

    def needs_scan_on_the_other_machine(self) -> bool:
        with patch.object(staff, "is_owner", return_value=False):
            return staff.needs_courier_scan()

    def test_mail_that_waits_after_a_rollback_gets_each_start_and_notice(self) -> None:
        for mailbox in self.mailboxes():
            with self.subTest(mailbox=mailbox):
                message = self.wait_in_courier(mailbox)
                self.assertEqual(self.roll_back(), self.wakes())
                self.end_well()
                self.assertEqual(self.resume(), self.wakes())
                self.end_well()
                row = staff.snapshot().by_id(self.member)
                assert row is not None
                self.starts = []
                staff.recover_after_restart(row)
                self.assertEqual(self.starts, self.wakes())
                self.end_well()
                self.boot += "-restarted"
                self.assertEqual(self.change(), [["restore"]])
                self.now += courier_index.DUE_NOTICE_SECONDS
                self.assertEqual((self.scan(), self.needs_scan_on_the_other_machine()), (1, True))
                self.end_well()
                courier_index.add_wakes(self.record, self.mailboxes())
                message.unlink()
                self.now += courier_index.DUE_NOTICE_SECONDS
                self.assertEqual((self.change(), self.scan(), self.due_files()), ([], 0, []))

    def test_a_rollback_without_mail_in_cargo_courier_gives_no_start_and_no_notice(self) -> None:
        for name in self.mailboxes():
            self.wait_in_courier(name).unlink()
        self.assertEqual((self.roll_back(), self.resume()), ([], []))
        self.boot = "boot-2"
        self.now += courier_index.DUE_NOTICE_SECONDS
        self.assertEqual((self.change(), self.scan(), self.due_files()), ([], 0, []))
        self.assertFalse(self.needs_scan_on_the_other_machine())

    def test_a_mailbox_whose_mail_is_with_send_py_gets_no_start_and_no_notice(self) -> None:
        for mailbox in self.mailboxes():
            _ = self.wait_in_courier(mailbox)
            courier_index.save_stop(self.record, mailbox, courier_index.MailboxStop.TAKEN, "member")
        self.assertEqual((self.roll_back(), self.resume()), ([], []))
        self.now += courier_index.DUE_NOTICE_SECONDS
        self.assertEqual((self.change(), self.scan(), self.due_files()), ([], 0, []))
        # A stop that did not end leaves the mail in cargo-courier.
        courier_index.save_stop(self.record, self.mailboxes()[0], courier_index.MailboxStop.STOPPING, "member")
        self.assertEqual(self.resume(), self.wakes())

    def test_a_folder_of_the_stopped_mailboxes_that_is_not_readable_counts_as_mail(self) -> None:
        _ = self.wait_in_courier(self.mailboxes()[0])
        _ = self.record.with_name(courier_index.COURIER_STOPPED).write_text("no folder")
        self.assert_unreadable_mail_counts()

    def test_a_new_transfer_wakes_the_mail_of_an_earlier_one(self) -> None:
        _ = self.wait_in_courier(self.mailboxes()[0])
        _ = self.roll_back()
        self.end_well()
        self.assertEqual(self.change(self.give_mailbox), self.wakes())

    def test_a_staff_write_without_the_folder_of_the_mailboxes_reads_no_mailbox(self) -> None:
        with (patch.object(staff, "courier_mailboxes", side_effect=AssertionError),
              patch.object(courier_index, "pending_folder", side_effect=AssertionError)):
            # Only a row of this machine can have a mailbox.
            self.assertEqual(self.change(lambda row: replace(self.give_mailbox(row), unknown_fields={})), [])
            self.assertFalse(self.needs_scan_on_the_other_machine())

    def test_a_mailbox_that_is_not_readable_counts_as_mail(self) -> None:
        for name in self.mailboxes():
            folder = courier_index.pending_folder(name)
            folder.parent.mkdir(parents=True)
            _ = folder.write_text("no folder")
        self.assert_unreadable_mail_counts()

    def test_a_folder_of_the_mailboxes_that_is_not_readable_counts_as_mail(self) -> None:
        folder = courier_index.pending_folder(self.mailboxes()[0]).parents[1]
        folder.parent.mkdir(parents=True, exist_ok=True)
        _ = folder.write_text("no folder")
        self.assert_unreadable_mail_counts()

    def assert_unreadable_mail_counts(self) -> None:
        """Each start of the member stays, and one line gives the cause."""
        with redirect_stderr(io.StringIO()) as errors:
            _ = self.roll_back()
            self.end_well()
            self.assertEqual(self.resume(), self.wakes())
        line, = set(errors.getvalue().splitlines())
        self.assertRegex(line, "^staff: cargo-courier is not started: .*Not a directory")

    def test_the_due_file_of_a_member_that_left_is_removed(self) -> None:
        self.save_boot()
        _ = self.change(self.give_mailbox)
        old = self.due("staff-sfffffffffff")
        _ = old.write_text(f"{self.now}\n")
        os.utime(old, (0, 0))
        self.assertEqual(self.change(), [])
        self.assertFalse(old.exists())

    def test_each_boot_gets_a_restore_until_one_ends_well(self) -> None:
        self.save_boot()
        _ = self.change(self.give_mailbox)
        self.end_well()
        self.assertEqual(self.change(), [])
        for boot in ("boot-2", "boot-3"):
            # The time between the two boots is less than the pause.
            self.boot = boot
            self.now += 1
            self.assertEqual((self.change(), self.change()), ([["restore"]], []))
        self.now += courier_index.DUE_PAUSE_SECONDS
        self.assertEqual(self.change(), [["restore"]])
        self.due("restore").unlink()
        self.now += courier_index.DUE_PAUSE_SECONDS
        self.assertEqual(self.change(), [])
        self.boot = "boot-4"
        with patch.object(boot_identity, "boot_identity", side_effect=FileNotFoundError):
            self.assertEqual(self.change(), [])

    def test_a_due_file_that_stays_gets_one_notice(self) -> None:
        self.save_boot()
        since = self.now
        self.assertEqual(self.change(self.give_mailbox), self.wakes())
        self.now = since + courier_index.DUE_NOTICE_SECONDS - 1
        self.assertEqual((self.change(), self.notices), (self.wakes(), []))
        for _ in range(3):
            self.now += courier_index.DUE_PAUSE_SECONDS
            self.assertEqual(self.change(), self.wakes())
        for (key, message), name in zip(self.notices, self.mailboxes(), strict=True):
            self.assertEqual(key, f"courier-due:{name}:{since}")
            self.assertEqual(message, f"cargo-courier did not complete the wake of the mailbox {name} in 10 minutes. "
                             + "Its held mail can wait. Staff writes start it again until it ends with 0.\n"
                             + f"The errors are in {self.record.with_name(courier_index.COURIER_LOG)}\n"
                             + f"Run this command by hand: cargo-courier wake --mailbox {name}")

    def scan(self, *, is_sent: bool = True) -> int:
        """Return the number of notices that one tick of the scan timer starts. It starts no program and changes no record."""
        self.starts, count, before = [], len(self.notices), self.record.read_bytes()
        with patch.object(courier_index, "ends_well", return_value=is_sent):
            staff.check_courier_work()
        self.assertEqual((self.starts, self.record.read_bytes()), ([], before))
        return len(self.notices) - count

    def test_the_scan_sends_one_notice_and_a_staff_write_starts_the_file_again(self) -> None:
        self.save_boot()
        since = self.now
        self.assertEqual(self.change(self.give_mailbox), self.wakes())
        # A new boot is work for a staff write only.
        self.boot = "boot-2"
        self.now = since + courier_index.DUE_NOTICE_SECONDS - 1
        self.assertEqual(self.scan(), 0)
        self.now += 1
        self.assertEqual((self.scan(), self.scan()), (2, 0))
        self.now += courier_index.NOTICE_PAUSE_SECONDS
        self.assertEqual(self.scan(), 0)
        self.assertEqual([key for key, _ in self.notices], [f"courier-due:{name}:{since}" for name in self.mailboxes()])
        self.assertEqual(self.change(), [["restore"], *self.wakes()])

    def test_a_notice_that_is_not_sent_is_tried_one_time_in_each_period(self) -> None:
        self.save_boot()
        since, period = self.now, courier_index.DUE_NOTICE_SECONDS
        _ = self.change(self.give_mailbox)
        # The first write of a period comes before the scan, after it, or with a start 10 s before the period.
        for first_write, write_is_first in ((0, True), (0, False), (290, False)):
            with self.subTest(first_write=first_write, write_is_first=write_is_first):
                self.now, self.notices = since, []
                courier_index.add_wakes(self.record, self.mailboxes())
                tries: list[int] = []
                for age in range(0, 4 * period, 10):
                    self.now, count = since + age, len(self.notices)
                    is_write = age % 300 == first_write
                    if is_write and write_is_first:
                        self.assertEqual(self.change(), self.wakes())
                    if age % 30 == 0:
                        _ = self.scan(is_sent=False)
                    if is_write and not write_is_first:
                        # The time of a failed try stops a start for one pause.
                        self.assertEqual(self.change(), [] if len(self.notices) > count else self.wakes())
                    tries += [age] * (len(self.notices) - count)
                self.assertEqual(tries, [age for age in (period, 2 * period, 3 * period) for _ in self.mailboxes()])
                self.assertEqual([key for key, _ in self.notices],
                                 [f"courier-due:{name}:{since}" for name in self.mailboxes()] * 3)

    def test_the_scan_repairs_a_damaged_file_and_sends_the_next_notice(self) -> None:
        self.save_boot()
        _ = self.change(self.give_mailbox)
        damaged = self.due("restore")
        _ = damaged.write_bytes(b"\xff\xfe")
        self.now += courier_index.DUE_NOTICE_SECONDS
        self.assertEqual(self.scan(), 2)
        self.assertTrue(damaged.read_text().startswith(f"{self.now} "))

    def test_the_notice_of_the_scan_names_the_mailbox_and_the_cause(self) -> None:
        self.save_boot()
        _ = self.change(self.give_mailbox)
        log, since = self.record.with_name(courier_index.COURIER_LOG), self.now
        self.now += courier_index.DUE_NOTICE_SECONDS
        _ = log.write_text("first\nno such mailbox\n")
        for program, last_start, log_time, cause in (
            (None, since, since + 1, "cargo-courier is not found in PATH, ~/.local/bin or ~/.cargo/bin"),
            ("/fixture/cargo-courier", 0, since + 1, "no start was made"),
            ("/fixture/cargo-courier", since, since + 1,
             "no start ended with 0. The last line of the log is: no such mailbox"),
            ("/fixture/cargo-courier", since, since - 1, "no start ended with 0"),
        ):
            for name in self.mailboxes():
                os.utime(self.due(name), (last_start, last_start))
            os.utime(log, (log_time, log_time))
            with self.subTest(cause=cause), patch.object(shutil, "which", return_value=program):
                self.assertEqual(self.scan(), 2)
                self.assertEqual([message for _, message in self.notices[-2:]], [
                    f"cargo-courier did not complete the wake of the mailbox {name} in 10 minutes. The cause: {cause}\n"
                    + "Its held mail can wait. cargo-courier or a staff write starts it again.\n"
                    + f"The errors are in {log}\n"
                    + f"Run this command by hand: cargo-courier wake --mailbox {name}" for name in self.mailboxes()])

    def test_a_staff_write_with_an_older_row_list_keeps_a_new_wake(self) -> None:
        self.save_boot()
        courier_index.add_wakes(self.record, self.mailboxes())
        courier_index.start_due(self.record, [], [])
        self.assertEqual(self.due_files(), self.mailboxes())
        courier_index.start_due(self.record, self.mailboxes(), [])
        self.assertEqual(self.starts, self.wakes())

    def test_the_scan_removes_the_file_of_an_old_conversation_but_not_with_a_wrong_machine_setting(self) -> None:
        self.save_boot()
        _ = self.change(self.give_mailbox)
        old = self.due(self.mailboxes()[0])
        self.assertEqual(self.change(self.new_session(0)), self.wakes())
        self.now += courier_index.DUE_NOTICE_SECONDS
        with (patch.object(staff, "same_worktree_host", side_effect=conf.Unusable("no machine")),
              self.assertRaises(conf.Unusable)):
            _ = self.scan()
        self.assertTrue(old.exists())
        self.assertEqual((self.scan(), old.exists()), (2, False))
        self.assertEqual([key.split(":")[1] for key, _ in self.notices], self.mailboxes())

    def test_only_the_staff_machine_or_a_machine_with_a_member_needs_the_scan(self) -> None:
        self.assertTrue(staff.needs_courier_scan())
        with patch.object(staff, "is_owner", return_value=False):
            self.assertFalse(staff.needs_courier_scan())
            _ = self.change(self.give_mailbox)
            self.assertTrue(staff.needs_courier_scan())
            with (patch.object(staff, "same_worktree_host", side_effect=conf.Unusable("no machine")),
                  redirect_stderr(io.StringIO()) as errors):
                self.assertFalse(staff.needs_courier_scan())
            self.assertEqual(errors.getvalue(), "staff: cargo-courier is not started: no machine\n")
        with patch.dict(os.environ, {"STAFF_FILE": str(self.record)}):
            self.assertFalse(staff.needs_courier_scan())

    def test_a_due_file_without_a_time_still_starts(self) -> None:
        self.save_boot()
        _ = self.change(self.give_mailbox)
        _ = self.due(f"staff-{self.member}").write_text("")
        self.now += courier_index.DUE_PAUSE_SECONDS
        os.utime(self.due(f"staff-{self.member}"), (0, 0))
        self.assertEqual((self.change(), self.notices), (self.wakes(), []))

    def test_a_resume_without_a_row_change_gets_a_wake(self) -> None:
        self.save_boot()

        def resume() -> list[list[str]]:
            self.starts = []
            row, = staff.snapshot().rows
            staff.recover_after_restart(row)
            return self.starts

        self.assertEqual(resume(), [])
        self.assertFalse(self.record.with_name(courier_index.COURIER_DUE).exists())
        _ = self.change(self.give_mailbox)
        self.end_well()
        self.assertEqual(resume(), self.wakes())
        self.now += courier_index.DUE_PAUSE_SECONDS
        self.assertEqual(self.change(), self.wakes())
        row, = staff.snapshot().rows
        with (redirect_stderr(io.StringIO()) as errors,
              patch.object(staff, "local_snapshot", side_effect=staff.StaffUnreadable("bad record"))):
            staff.recover_after_restart(row)
        self.assertEqual(errors.getvalue(), "staff: cargo-courier is not started: bad record\n")

    def test_a_resume_wakes_the_staff_mailbox_and_the_mailbox_of_the_conversation(self) -> None:
        self.save_boot()
        for home, family in ((".claude3", "session"), (".codex2", "codex")):
            with self.subTest(family=family):
                _ = self.change(lambda row, home=home: replace(self.give_mailbox(row), home=staff.SessionHome(self.root / home)))
                self.end_well()
                self.starts = []
                row, = staff.snapshot().rows
                staff.recover_after_restart(row)
                self.assertEqual(self.starts, [["wake", "--mailbox", f"{family}-{row.current_session}"],
                                               ["wake", "--mailbox", f"staff-{row.id}"]])
                self.assertEqual(self.due_files(), self.mailboxes(family))
                self.end_well()

    def test_a_new_conversation_replaces_the_file_of_the_old_one(self) -> None:
        self.save_boot()
        _ = self.change(self.give_mailbox)
        old = self.mailboxes()
        self.assertEqual(self.due_files(), old)
        self.now += courier_index.DUE_PAUSE_SECONDS
        self.assertEqual(self.change(self.new_session(0)), self.wakes())
        self.assertNotEqual(self.mailboxes(), old)
        self.assertEqual(self.due_files(), self.mailboxes())

    def test_a_row_without_a_conversation_has_only_the_staff_mailbox(self) -> None:
        row, = staff.snapshot().rows
        self.assertEqual(staff.courier_mailboxes(replace(row, current_session=staff.StaffId(""))), [f"staff-{self.member}"])

    def test_a_member_that_cannot_take_mail_gets_no_wake_at_a_resume(self) -> None:
        self.save_boot()
        _ = self.change(self.give_mailbox)
        self.end_well()
        hold = "2026-12-25T00:00:00+00:00", "fixture", "fixture"
        row, = staff.snapshot().rows
        for held in (replace(row, paused=staff.Paused(*hold)), replace(row, exited=staff.Exited(*hold))):
            self.starts = []
            staff.recover_after_restart(held)
            self.assertEqual(self.starts, [])


class CourierDueScriptTests(StaffTestCase):
    def test_only_a_good_end_removes_the_due_file(self) -> None:
        program, due = self.root / "cargo-courier", self.root / "staff-s0a1b2c3d4e5"
        words = ["wake", "--mailbox", due.name]
        for status, stays in ((3, True), (0, False)):
            with self.subTest(status=status):
                _ = program.write_text(f'#!/bin/sh\n[ "$*" = "{" ".join(words)}" ] || exit 9\nexit {status}\n')
                program.chmod(0o700)
                _ = due.write_text("reason\n")
                done = subprocess.run(["/bin/sh", "-c", courier_index.DUE_SCRIPT, "sh", str(due), "reason", str(program), *words],
                                      timeout=TEST_HANG_GUARD_SECS, check=False)
                self.assertEqual((done.returncode, due.exists()), (status, stays))

    def test_an_earlier_wake_does_not_remove_the_file_of_a_later_reason(self) -> None:
        _ = os.environ.pop("STAFF_FILE")
        record, mailbox = self.root / "courier/staff.json", "staff-s0a1b2c3d4e5"
        due = record.with_name(courier_index.COURIER_DUE) / mailbox
        program = self.root / "cargo-courier"
        _ = program.write_text("#!/bin/sh\nexit 0\n")
        program.chmod(0o700)
        commands: list[list[str]] = []

        def start(command: list[str], **_options: object) -> None:
            commands.append(command)

        # Both reasons come at the same time.
        with (patch.object(boot_identity, "boot_identity", side_effect=FileNotFoundError), patch.object(time, "time", lambda: 1.0),
              patch.object(shutil, "which", return_value=str(program)), patch.object(subprocess, "Popen", start)):
            for _ in range(2):
                courier_index.add_wakes(record, [mailbox])
                courier_index.start_due(record, [mailbox], [mailbox])
        for command, stays in zip(commands, (True, False), strict=True):
            _ = subprocess.run(command, timeout=TEST_HANG_GUARD_SECS, check=False)
            self.assertEqual(due.exists(), stays)

    def test_a_failed_wake_leaves_only_its_own_file(self) -> None:
        _ = os.environ.pop("STAFF_FILE")
        record, program = self.root / "courier/staff.json", self.root / "cargo-courier"
        names = ["session-fixture", "staff-s0a1b2c3d4e5"]
        _ = program.write_text('#!/bin/sh\n[ "$3" != session-fixture ]\n')
        program.chmod(0o700)
        commands: list[list[str]] = []

        def start(command: list[str], **_options: object) -> None:
            commands.append(command)

        with (patch.object(boot_identity, "boot_identity", side_effect=FileNotFoundError),
              patch.object(shutil, "which", return_value=str(program)), patch.object(subprocess, "Popen", start)):
            courier_index.add_wakes(record, names)
            courier_index.start_due(record, names, names)
        codes = [subprocess.run(command, timeout=TEST_HANG_GUARD_SECS, check=False).returncode for command in commands]
        self.assertEqual(codes, [1, 0])
        self.assertEqual(os.listdir(record.with_name(courier_index.COURIER_DUE)), names[:1])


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
        # With its own state folder, the process is a server on a copy of the List, which sends no message.
        markers = (build_folders.GATE_MODULE_FOLDER_ENV, build_folders.GATE_MODULE_TEMP_DIR, build_folders.TEST_RUN_FOLDER_ENV,
                   showrunner_state.STATE_ROOT_ENV)
        refused = self.root / "refused"
        environment = {name: value for name, value in os.environ.items() if name not in markers}
        done = subprocess.run(commands[0], env={**environment, "TEST_SENDER_GUARD": str(refused)}, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=False)
        self.assertEqual((done.returncode, done.stderr, refused.exists()), (0, "", False))
        self.assertEqual(json.loads(sender.with_name("sent.json").read_text()), [
            "--to", f"staff:{holder.id}", "--from", "courier_index_notice", "--key", key, "--once-per-key", message])

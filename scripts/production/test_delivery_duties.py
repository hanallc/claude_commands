"""The two delivery duties and the generation number of their holder, on a private staff record."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import redirect_stderr
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import io
import os
from pathlib import Path
import shutil
from unittest.mock import patch

from scripts.production import staff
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
            install("exec sleep 30")
            with patch.object(staff, "COURIER_INDEX_SECONDS", 0.05):
                self.assertIn("timed out", rename("slow"))
        with patch.object(shutil, "which", return_value=None):
            self.assertEqual(rename("lost"), f"{fault}cargo-courier is not in the PATH of this process\n")

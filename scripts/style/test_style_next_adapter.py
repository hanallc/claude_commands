"""Tests for the adapter that applies a `cargo style next` reply with the Python ledger writers."""

from __future__ import annotations

import json
import stat
import tempfile
import unittest
from pathlib import Path
from typing import cast

from scripts.lib import berth_board
from scripts.style import style_ledger, style_next_adapter, style_plan
from scripts.style.ledger_test_support import LedgerTestCase, ticket_owner_id
from scripts.style.style_next_adapter import Observation, StaleSelection
from scripts.style.unit_plans import AllCrates, PilotCrates

OBSERVED = Observation("a" * 40, "b" * 40, "c" * 40, {"global:rust/rule.md": "d" * 40}, "absent")


def state(board: berth_board.Board | berth_board.BoardUnavailable) -> style_next_adapter.SelectionState:
    return style_next_adapter.SelectionState(
        unit=style_next_adapter.UnitIdentity("unit-id", "style", "natedev-style"),
        branch_point="main", families=("names", "values"), first_files=frozenset({"b.rs", "a.rs"}),
        family_pilot_scopes={"names": AllCrates(), "values": PilotCrates(frozenset({"crates/beta", "crates/alpha"}))},
        board=board, unit_file_holders={"worker": frozenset({"z.rs", "y.rs"})}, open_tickets=2,
        worktree=Path("/work"), pending_sync=None, proposals_folder=Path("/proposals"), production_id="owner",
        mechanical_rules=frozenset({"global:rust/rule.md"}))


class ObservationTests(unittest.TestCase):
    def test_an_equal_observation_passes(self) -> None:
        style_next_adapter.check_current(OBSERVED, OBSERVED)

    def test_each_moved_field_refuses_and_names_the_field(self) -> None:
        moved = {
            "main tip": Observation("e" * 40, OBSERVED.synced_tip, OBSERVED.unit_tip, OBSERVED.rule_pins, "absent"),
            "synced tip": Observation(OBSERVED.main_tip, None, OBSERVED.unit_tip, OBSERVED.rule_pins, "absent"),
            "unit tip": Observation(OBSERVED.main_tip, OBSERVED.synced_tip, "e" * 40, OBSERVED.rule_pins, "absent"),
            "rule pins": Observation(OBSERVED.main_tip, OBSERVED.synced_tip, OBSERVED.unit_tip, {}, "absent"),
            "ledger revision": Observation(OBSERVED.main_tip, OBSERVED.synced_tip, OBSERVED.unit_tip,
                                           OBSERVED.rule_pins, 3),
        }
        for name, live in moved.items():
            with self.subTest(name), self.assertRaisesRegex(StaleSelection, f"the {name} changed"):
                style_next_adapter.check_current(OBSERVED, live)

    def test_the_reply_observation_reads_unavailable_tips_as_none(self) -> None:
        value = {"main_tip": "a" * 40, "synced_tip": None, "unit_tip": None, "rule_pins": {"r": "b"},
                 "ledger_revision": "absent"}
        self.assertEqual(style_next_adapter.observation(value),
                         Observation("a" * 40, None, None, {"r": "b"}, "absent"))


class StateTests(unittest.TestCase):
    def test_the_state_file_sorts_sets_and_names_each_scope(self) -> None:
        value = state(berth_board.BoardUnavailable("berth down")).value()
        self.assertEqual(value["first_files"], ["a.rs", "b.rs"])
        self.assertEqual(value["family_pilot_scopes"], {"names": {"kind": "all_crates"},
                                                        "values": {"kind": "crates",
                                                                   "crates": ["crates/alpha", "crates/beta"]}})
        self.assertEqual(value["board"], {"status": "unavailable", "reason": "berth down"})
        self.assertEqual(value["unit_file_holders"], {"worker": ["y.rs", "z.rs"]})
        self.assertNotIn("pending_sync", value)
        self.assertEqual(value["proposals_folder"], "/proposals")


class CargoStyleRunTests(unittest.TestCase):
    def binary(self, stdout: str, code: int, stderr: str = "") -> Path:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = folder / "cargo-style"
        _ = path.write_text("#!/bin/sh\n" + f"printf '%s' '{stdout}'\n" + f"printf '%s\\n' '{stderr}' >&2\n"
                            + f"exit {code}\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def run_binary(self, binary: Path) -> dict[str, object]:
        return style_next_adapter.run_cargo_style("next", Path("/repo"), Path("/ledger.sqlite"), "unit-id",
                                                  state(berth_board.BoardUnavailable("down")), binary)

    def test_one_reply_line_is_the_reply(self) -> None:
        reply = self.run_binary(self.binary(json.dumps({"schema": 1, "status": "resume", "ticket": "7"}) + "\n", 0))
        self.assertEqual(reply["ticket"], "7")

    def test_the_unavailable_board_exit_still_reads_the_reply(self) -> None:
        reply = self.run_binary(self.binary(json.dumps({"schema": 1, "status": "unavailable"}) + "\n", 4))
        self.assertEqual(reply["status"], "unavailable")

    def test_a_failed_run_refuses_with_its_last_error_line(self) -> None:
        with self.assertRaisesRegex(style_ledger.LedgerError, "^cargo-style: ledger locked$"):
            _ = self.run_binary(self.binary("", 1, "cargo-style: ledger locked"))

    def test_a_reply_of_another_schema_refuses(self) -> None:
        with self.assertRaisesRegex(style_ledger.LedgerError, "schema 2"):
            _ = self.run_binary(self.binary(json.dumps({"schema": 2}) + "\n", 0))

    def test_more_than_one_reply_line_refuses(self) -> None:
        with self.assertRaisesRegex(style_ledger.LedgerError, "2 reply lines"):
            _ = self.run_binary(self.binary('{"schema": 1}\n{"schema": 1}\n', 0))


class OutcomeTests(unittest.TestCase):
    def outcome(self, reply: dict[str, object]) -> style_plan.NextPhase:
        # Only a selected ticket reads the refill, and no case here selects one.
        return style_plan._rust_outcome(reply, cast(style_plan.RustRefill, cast(object, None)))  # pyright: ignore[reportPrivateUsage]

    def test_each_wait_maps_to_its_python_result(self) -> None:
        families = [{"family": "names", "reason": "waiting for sync"}]
        reasons = (style_plan.FamilyIdleReason("names", "waiting for sync"),)
        cases: list[tuple[dict[str, object], style_plan.NextPhase]] = [
            ({"status": "resume", "ticket": "4"}, style_plan.Resumed("4")),
            ({"status": "merge_wait", "ticket": "4", "checkpoint": "abc", "reason": "two waiting checkpoints",
              "families": families}, style_plan.WaitingForMerge("4", "abc", "two waiting checkpoints", reasons)),
            ({"status": "sync_wait", "count": 2, "reason": "queued main sync", "families": families},
             style_plan.WaitingForSync(2, "queued main sync", reasons)),
            ({"status": "structure_wait", "crates": ["crates/alpha"], "count": 1, "families": families},
             style_plan.WaitingForStructure(("crates/alpha",), 1, reasons)),
            ({"status": "merge_style_branch_first", "cell_count": 3, "unit_tip": "u", "style_branch": "s",
              "families": families}, style_plan.MergeStyleBranchFirst(3, "u", "s", reasons)),
            ({"status": "unit_needs_synced_tip", "unit_tip": "u", "synced_tip": "s", "families": families},
             style_plan.UnitNeedsSyncedTip("u", "s", reasons)),
            ({"status": "unavailable", "prerequisite": {"kind": "board", "reason": "down"}},
             berth_board.BoardUnavailable("down")),
        ]
        for reply, expected in cases:
            with self.subTest(reply["status"]):
                result = self.outcome(reply)
                self.assertEqual(result, expected)
                if isinstance(result, style_plan.WaitingForMerge | style_plan.WaitingForSync
                              | style_plan.WaitingForStructure | style_plan.MergeStyleBranchFirst
                              | style_plan.UnitNeedsSyncedTip):
                    self.assertEqual(result.families, reasons)

    def test_an_unknown_status_refuses(self) -> None:
        with self.assertRaisesRegex(style_ledger.LedgerError, "unknown status 'later'"):
            _ = self.outcome({"status": "later"})


class NoteTests(unittest.TestCase):
    def test_notes_print_in_the_python_selection_form(self) -> None:
        note_line = style_plan._note_line  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(note_line({"kind": "assignment_wait", "ticket": "4", "reason": "overlap: a.rs held by ticket 3"}),
                         "waiting 4: overlap: a.rs held by ticket 3")
        self.assertEqual(note_line({"kind": "unsynced_change", "ticket": "4", "path": "a.rs", "commit": "1234567890",
                                    "synced_tip": "abcdef0123"}),
                         "waiting for sync: 4: a.rs changed in 1234567, not in the synced tip abcdef0")
        self.assertEqual(note_line({"kind": "finding_wait", "issue": "d.md", "path": "a.rs", "count": 1,
                                    "reason": "changed since it was judged"}),
                         "waiting d.md: a.rs changed since it was judged (1 finding)")
        self.assertEqual(note_line({"kind": "decision_waive", "issue": "d.md", "count": 2, "reason": "gone"}),
                         "waived 2 findings in d.md: gone")
        self.assertEqual(note_line({"kind": "made_before_decisions", "ticket": "9"}),
                         "waiting " + style_plan.made_before_decisions("9"))


class EffectTests(LedgerTestCase):
    def test_ticket_add_assign_and_sync_wait_use_the_python_writers(self) -> None:
        rule = self.rule("adapter-rule")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip)
        unit = ticket_owner_id("names")
        identity = ledger.next_ticket_id()
        # The counter advanced above, so the reply's counter is the following id.
        following = int(identity) + 1
        context = style_next_adapter.EffectContext(ledger, self.repo)
        style_next_adapter.apply_effects(context, [
            {"kind": "advance_ticket_counter", "value": following},
            {"kind": "ticket_add", "row": {"id": str(following), "unit": unit, "kind": "read", "family": "names",
                                           "crate": "crates/alpha", "files": ["crates/alpha/src/lib.rs"],
                                           "rules": [rule], "rule": "", "sites": [], "cells": [],
                                           "rule_blobs": {rule: self.blob(rule)}}},
            {"kind": "ticket_assign", "ticket": str(following), "branch": "natedev-style"},
            {"kind": "wait_for_sync", "unit": unit},
            {"kind": "write_pending_sync", "target": "f" * 40},
        ])
        ticket = ledger.ticket_get(str(following))
        self.assertEqual((ticket["state"], ticket["files"]), ("assigned", ["crates/alpha/src/lib.rs"]))
        self.assertIn(unit, {wait.unit for wait in ledger.sync_waits()})
        pending = style_ledger.publication_path(self.repo, "pending-sync")
        self.assertEqual(pending.read_text(), "f" * 40 + "\n")
        style_next_adapter.apply_effects(context, [{"kind": "clear_sync_wait", "unit": unit},
                                                   {"kind": "delete_pending_sync"}])
        self.assertNotIn(unit, {wait.unit for wait in ledger.sync_waits()})
        self.assertFalse(pending.exists())

    def test_a_moved_ticket_counter_refuses(self) -> None:
        ledger = self.ledger()
        context = style_next_adapter.EffectContext(ledger, self.repo)
        with self.assertRaisesRegex(StaleSelection, "next ticket id"):
            style_next_adapter.apply_effect(context, {"kind": "advance_ticket_counter", "value": 999999})

    def test_a_ticket_pinned_at_another_rule_blob_refuses(self) -> None:
        rule = self.rule("adapter-rule")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip)
        row: dict[str, object] = {"id": ledger.next_ticket_id(), "unit": ticket_owner_id("names"), "kind": "read",
                                  "family": "names", "crate": "crates/alpha", "files": ["crates/alpha/src/lib.rs"],
                                  "rules": [rule], "rule": "", "sites": [], "cells": [], "rule_blobs": {rule: "0" * 40}}
        with self.assertRaisesRegex(StaleSelection, "pinned"):
            style_next_adapter.add_ticket(ledger, row)

    def test_an_unknown_effect_refuses(self) -> None:
        context = style_next_adapter.EffectContext(self.ledger(), self.repo)
        with self.assertRaisesRegex(style_ledger.LedgerError, "unknown effect 'later'"):
            style_next_adapter.apply_effect(context, {"kind": "later"})


if __name__ == "__main__":
    _ = unittest.main()

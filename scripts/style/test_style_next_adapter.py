"""Tests for the adapter that applies a `cargo style next` reply with the ledger writers."""

from __future__ import annotations

import hashlib
import io
import json
import os
import runpy
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Generator, Iterable
from contextlib import closing, contextmanager, redirect_stdout
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest import mock

from scripts.lib import berth_board
from scripts.production.issues import Issue
from scripts.production import proposal_issue, record_store, session_staff, staff
from scripts.style import _rule_request, rules, unit_files
from scripts.style import style_config, style_ledger, style_next_adapter, style_plan, style_proposals, style_reader, style_stage_times
from scripts.style.ledger_test_support import DEFAULT_STYLE_ASSIGNMENTS, LedgerTestCase, PARENT_FILE, ticket_owner_id
from scripts.style.live_proposals import ProposalFiles, supplied
from scripts.style.style_plan_test_support import StylePlanFixture
from scripts.style.style_next_adapter import NoLedgerRevision, Observation, PresentLedgerRevision, StaleSelection
from scripts.style.style_reader_test_support import fixed_reader
from scripts.style.unit_plans import AllCrates, PilotCrates

OBSERVED = Observation("a" * 40, "b" * 40, "c" * 40, {"global:rust/rule.md": "d" * 40}, NoLedgerRevision())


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
        for revision in ("absent", 3, {"revision": 3}):
            with self.subTest(revision=revision):
                observed = style_next_adapter.observation({
                    "main_tip": OBSERVED.main_tip, "synced_tip": OBSERVED.synced_tip,
                    "unit_tip": OBSERVED.unit_tip, "rule_pins": dict(OBSERVED.rule_pins),
                    "ledger_revision": revision,
                })
                expected = OBSERVED if revision == "absent" else replace(OBSERVED, ledger_revision=PresentLedgerRevision(3))
                style_next_adapter.check_current(observed, expected)

    def test_boolean_revisions_are_refused(self) -> None:
        for revision in (True, {"revision": True}):
            with self.subTest(revision=revision), self.assertRaisesRegex(
                style_ledger.LedgerError, "expected an unsigned 64-bit integer"
            ):
                _ = style_next_adapter.observation({
                    "main_tip": None, "synced_tip": None, "unit_tip": None, "rule_pins": {},
                    "ledger_revision": revision,
                })

    def test_each_moved_field_refuses_and_names_the_field(self) -> None:
        observed_revision = style_next_adapter.observation({
            "main_tip": OBSERVED.main_tip, "synced_tip": OBSERVED.synced_tip,
            "unit_tip": OBSERVED.unit_tip, "rule_pins": dict(OBSERVED.rule_pins), "ledger_revision": {"revision": 3},
        })
        moved = (
            ("main tip", OBSERVED, replace(OBSERVED, main_tip="e" * 40)),
            ("synced tip", OBSERVED, replace(OBSERVED, synced_tip=None)),
            ("unit tip", OBSERVED, replace(OBSERVED, unit_tip="e" * 40)),
            ("rule pins", OBSERVED, replace(OBSERVED, rule_pins={})),
            ("ledger revision", OBSERVED, replace(OBSERVED, ledger_revision=PresentLedgerRevision(3))),
            ("ledger revision", observed_revision, replace(OBSERVED, ledger_revision=PresentLedgerRevision(4))),
        )
        for name, observed, live in moved:
            with self.subTest(name), self.assertRaisesRegex(StaleSelection, f"the {name} changed"):
                style_next_adapter.check_current(observed, live)

    def test_the_reply_observation_reads_unavailable_tips_as_none(self) -> None:
        for value, revision in (("absent", NoLedgerRevision()), ({"revision": 3}, PresentLedgerRevision(3))):
            with self.subTest(revision=value):
                reply = {"main_tip": "a" * 40, "synced_tip": None, "unit_tip": None, "rule_pins": {"r": "b"},
                         "ledger_revision": value}
                self.assertEqual(style_next_adapter.observation(reply),
                                 Observation("a" * 40, None, None, {"r": "b"}, revision))


class StateTests(unittest.TestCase):
    def test_board_projection_has_stable_order(self) -> None:
        one = berth_board.Reservation("1", "main", Path("/one"), "one", ("z.rs", "a.rs"), "active", "blocking")
        two = replace(one, reservation_id="2", scopes=("b.rs",), edit_blocking_status="clear")
        board = berth_board.Board((one, two))
        reordered = berth_board.Board((two, replace(one, scopes=tuple(reversed(one.scopes)))))
        self.assertEqual(state(board).value(), state(reordered).value())

    def test_board_pass_identifies_the_read_after_the_wait(self) -> None:
        first = state(berth_board.BoardUnavailable("berth down"))
        self.assertEqual(first.value()["board_pass"], {
            "first": {"status": "unavailable", "reason": "the adapter has not read the reservation board"}})
        second = replace(first, wait_registered=True, board=berth_board.Board(())).value()
        self.assertEqual(second["board_pass"], "after_wait")
        self.assertEqual(second["board"], {"status": "available", "reservations": []})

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
        binary = self.binary(json.dumps({"schema": 1, "status": "resume", "ticket": "7"}) + "\n", 0)
        directory = binary.parent / "timings"
        variable = style_stage_times.STAGE_DIRECTORY
        for enabled in (False, True):
            with self.subTest(enabled=enabled), mock.patch.dict(os.environ):
                _ = os.environ.pop(variable, None)
                if enabled:
                    os.environ[variable] = str(directory)
                    with style_next_adapter.record_next_phase(time.monotonic()):
                        reply = self.run_binary(binary)
                else:
                    with mock.patch.object(style_stage_times.AdapterStageTimes, "call", side_effect=AssertionError()):
                        reply = self.run_binary(binary)
                self.assertEqual(reply["ticket"], "7")
                paths = tuple(directory.glob("adapter-*.json"))
                if not enabled:
                    self.assertEqual(paths, ())
                    continue
                report, = style_stage_times.read_reports(paths, style_stage_times.ADAPTER_STAGES)
                stages = {row["name"]: row["seconds"] for row in report["stages"]}
                self.assertEqual(tuple(stages), ("start", "withdrawal", "proposals", "board", "dirty_paths",
                                                "cargo_style", "publication", "other"))
                self.assertGreater(stages["cargo_style"], 0.0)
                self.assertAlmostEqual(sum(stages.values()), report["total_seconds"], places=8)
        with self.subTest(route="CLI without timings"), mock.patch.dict(os.environ):
            _ = os.environ.pop(variable, None)
            with (mock.patch.object(sys, "argv", [style_plan.__file__, "next-phase", "--help"]),
                  mock.patch.object(style_next_adapter, "record_next_phase",
                                    side_effect=AssertionError("the untimed CLI entered the timing context")),
                  redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as exit_status):
                _ = cast(object, runpy.run_path(style_plan.__file__, run_name="__main__"))
            self.assertEqual(exit_status.exception.code, 0)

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

    def test_each_wait_maps_to_its_refill_result(self) -> None:
        families = [{"family": "names", "reason": "waiting for sync"}]
        reasons = (style_plan.FamilyIdleReason("names", "waiting for sync"),)
        cases: list[tuple[dict[str, object], style_plan.NextPhase]] = [
            ({"status": "resume", "ticket": "4"}, style_plan.Resumed("4")),
            ({"status": "merge_wait", "ticket": "4", "checkpoint": "abc", "reason": "two waiting checkpoints",
              "families": families}, style_plan.WaitingForMerge("4", "abc", "two waiting checkpoints", reasons)),
            ({"status": "sync_wait", "unclassified": 2, "reason": "queued main sync", "families": families},
             style_plan.WaitingForSync(2, "queued main sync", reasons)),
            ({"status": "structure_wait", "crates": ["crates/alpha"], "unclassified": 1, "families": families},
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
    def test_notes_print_in_the_selection_form(self) -> None:
        note_line = style_plan._note_line  # pyright: ignore[reportPrivateUsage]
        rank = {"kind": "rank_wait", "path": "a.rs", "higher_family": "types"}
        self.assertEqual(note_line(rank), "waiting: a.rs has open types work")
        self.assertEqual(note_line({**rank, "family": "values"}), "waiting values: a.rs has open types work")
        self.assertEqual(note_line({"kind": "assignment_wait", "ticket": "4", "reason": "overlap: a.rs held by ticket 3"}),
                         "waiting 4: overlap: a.rs held by ticket 3")
        self.assertEqual(note_line({"kind": "unsynced_change", "ticket": "4", "path": "a.rs", "commit": "1234567890",
                                    "synced_tip": "abcdef0123"}),
                         "waiting for sync: 4: a.rs changed in 1234567, not in the synced tip abcdef0")
        for kind, verb in (("decision_skip", "skipped"), ("decision_close", "closed"), ("decision_wait", "waiting")):
            for reason in ("missing body", "d.md: missing body"):
                self.assertEqual(note_line({"kind": kind, "issue": "d.md", "reason": reason}),
                                 f"{verb} d.md: missing body")
        self.assertEqual(note_line({"kind": "finding_wait", "issue": "d.md", "path": "a.rs", "count": 1,
                                    "reason": "changed since it was judged"}),
                         "waiting d.md: a.rs changed since it was judged (1 finding)")
        self.assertEqual(note_line({"kind": "decision_waive", "issue": "d.md", "count": 2, "reason": "gone"}),
                         "waived 2 findings in d.md: gone")
        self.assertEqual(note_line({"kind": "made_before_decisions", "ticket": "9"}),
                         "waiting " + style_plan.made_before_decisions("9"))

    def test_outside_candidate_counts_render_the_same_bytes_as_the_items(self) -> None:
        declaration = {"keyword": "struct", "name": "Peer", "owner": {"kind": "module_item"}}
        note = {"kind": "follow", "finding_id": "a" * 16, "rule": "global:rust/sample.md",
                "path": "src/lib.rs", "line": 6,
                "outcome": {"declaration": {"status": "outside_rename_unresolved", "declaration": declaration}}}
        proof = {"status": "not_proven", "reasons": ["mapped site not proved"],
                 "mapped": {"kind": "mapped_no_declaration", "path": "src/lib.rs", "line": 12}}
        items = [{"path": f"src/peer_{index}.rs", "declaration": declaration, "line": 1,
                  "unchanged": 2, "old_nonblank_count": 2, "checks": checks}
                 for index, checks in enumerate(([], ["owner differs", "body check failed", "body check failed"],
                                                 ["body check failed"]))]
        counts = {"total": 3, "passed": 1, "check_counts": {"owner differs": 1, "declaration not gained": 0,
                                                           "body check failed": 2}, "no_checks": 1}
        expected = (b"left aaaaaaaaaaaaaaaa global:rust/sample.md src/lib.rs:6: "
                    b"outside rename not proved: mapped site not proved; "
                    b"candidates: 3 (passed: 1, body check failed: 2, owner differs: 1); "
                    b"mapped site src/lib.rs:12 declares no declaration")
        note_line = style_plan._note_line  # pyright: ignore[reportPrivateUsage]
        for fields in ({"items": items}, counts):
            with self.subTest(fields=tuple(fields)):
                evidence = {**proof, "candidates": {"kind": "examined_candidates", **fields}}
                refusal = {"status": "refused", "proof": evidence, "summary": "unused summary"}
                self.assertEqual(note_line({**note, "outside_refusal": refusal}).encode(), expected)


class EffectTests(LedgerTestCase):
    def test_ticket_add_assign_and_sync_wait_use_the_ledger_writers(self) -> None:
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

    def test_the_drop_effect_requires_a_queued_ticket(self) -> None:
        rule = self.rule("adapter-drop")
        ledger = self.ledger()
        ledger.set_tip(self.initial_tip)
        ticket = ledger.next_ticket_id()
        ledger.ticket_add(ticket, ticket_owner_id("names"), "read", "names", "crates/alpha", [self.sources[0]], [rule])
        context = style_next_adapter.EffectContext(ledger, self.repo)
        effect = {"kind": "ticket_drop", "ticket": ticket, "reason": "files busy"}
        ledger.ticket_assign(ticket, "main")
        ledger.record(rule, self.sources[0], self.initial_tip, self.blob(rule), "clean", ticket=ticket, worker="test",
                      input_scope=style_ledger.DeclaredInputScope.RULE)
        with self.assertRaisesRegex(style_ledger.LedgerError, "expected a queued ticket, found assigned"):
            style_next_adapter.apply_effects(context, [effect])
        self.assertEqual(ledger.ticket_get(ticket)["state"], "assigned")
        ledger.ticket_checkpoint(ticket, self.initial_tip)
        with self.assertRaisesRegex(style_ledger.LedgerError, "expected a queued ticket, found checkpointed"):
            style_next_adapter.apply_effects(context, [effect])
        self.assertEqual(ledger.ticket_get(ticket)["state"], "checkpointed")
        queued = ledger.next_ticket_id()
        ledger.ticket_add(queued, ticket_owner_id("names"), "read", "names", "crates/alpha", [self.sources[1]], [rule])
        effect["ticket"] = queued
        style_next_adapter.apply_effects(context, [effect])
        self.assertEqual(ledger.ticket_get(queued)["state"], "dropped")
        with self.assertRaisesRegex(style_ledger.LedgerError, "expected a queued ticket, found dropped"):
            style_next_adapter.apply_effects(context, [effect])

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

    def test_refreshes_after_the_lock_share_writer_inputs_until_the_folder_changes(self) -> None:
        ledger = self.ledger()
        context = style_next_adapter.EffectContext(ledger, self.repo)
        first = self.root / "first"
        second = self.root / "second"
        first.mkdir()
        second.mkdir()

        def refresh(folder: Path, name: str) -> dict[str, object]:
            issue = folder / (name + ".md")
            _ = issue.write_text("---\nstatus: open\n---\n")
            return {"kind": "refresh", "issue": str(issue), "parent": name}

        effects = [refresh(first, "a"), refresh(first, "b"), refresh(second, "c"),
                   {"kind": "wait_for_sync", "unit": ticket_owner_id("names")}, refresh(second, "d")]
        with (mock.patch.object(style_proposals, "decision_writer", wraps=style_proposals.decision_writer) as writer,
              mock.patch.object(style_proposals.DecisionWriter, "refresh", autospec=True) as write,
              style_next_adapter.effects_write(context)):
            style_next_adapter.apply_effects(context, effects)
            write.assert_not_called()
        self.assertEqual([cast(tuple[style_ledger.Ledger, Path, str], call.args)[1] for call in writer.call_args_list],
                         [first, second])
        calls = [cast(tuple[style_proposals.DecisionWriter, Issue], call.args) for call in write.call_args_list]
        self.assertEqual([(item.parent, issue.path.stem) for item, issue in calls], [(name, name) for name in "abcd"])


class FollowEffectTests(LedgerTestCase):
    def mixed_follow(self) -> tuple[style_ledger.Ledger, dict[str, object], tuple[str, ...]]:
        moved_from = "crates/alpha/src/b.rs"
        moved_to = self.sources[1]
        removed_from = "crates/alpha/src/c.rs"
        renamed_at = "crates/alpha/src/rename.rs"
        kept_at = self.sources[0]
        moved = "pub struct Moving;\n"
        removed = "pub enum Removed { One, Two }\n"
        renamed = "pub fn old_name() {}\n"
        self.write(moved_from, moved)
        self.write(removed_from, removed)
        self.write("crates/alpha/src/removal_twin.rs", removed)
        self.write(renamed_at, renamed)
        ledger, rule, site = self.site_fixture()
        read = ledger.synced_commit()
        blob = self.blob(rule)

        def hold(path: str, source: str, kind: style_ledger.FindingKind, before: str, after: str) -> str:
            ticket = ledger.next_ticket_id()
            ledger.ticket_add(ticket, ticket_owner_id("judge"), "read", "names", "crates/alpha", [path], [rule])
            ledger.ticket_assign(ticket, "main")
            _ = ledger.ticket_base(ticket)
            finding = ledger.hold(rule, path, 1, source.strip(), kind, before, after, blob, ticket)
            ledger.ticket_drop(ticket)
            return finding.finding_id

        move_id = hold(moved_from, moved, "restructure", "move the declaration", "use another file")
        remove_id = hold(removed_from, removed, "restructure", "change the cases", "use a type")
        rename_id = hold(renamed_at, renamed, "rename", "old_name", "new_name")
        keep_id = hold(kept_at, "pub fn value() -> u32 { 1 }", "rename", "value", "new_value")
        issue = self.root / "decision.md"
        ledger.file_held(rename_id, issue)
        _ = issue.write_text("---\nstatus: open\ntags: [proposal, style]\nunit: names\n"
                             + f"style_rule: {rule}\nstyle_crate: crates/alpha\nstyle_rule_blob: {self.blob(rule)}\n---\n"
                             + "<!-- style-decision:start -->\nParent: style\n<!-- style-decision:end -->\n")
        site_before = (self.repo / PARENT_FILE).read_text()
        tip = self.commit_tip(ledger, {moved_from: None, moved_to: moved, removed_from: None,
                                       renamed_at: renamed.replace("old_name", "new_name"),
                                       PARENT_FILE: "// Lead comment.\n" + site_before})

        def declaration(keyword: str, name: str) -> dict[str, object]:
            return {"keyword": keyword, "name": name, "owner": {"kind": "module_item"}}

        def anchor(path: str, line: int) -> dict[str, object]:
            return {"commit": read, "path": path, "line": line}

        claims: list[dict[str, object]] = [
            {"finding_id": move_id, "anchor": {"status": "anchored", **anchor(moved_from, 1)},
             "declaration": {"status": "declaration_moved", "declaration": declaration("struct", "Moving"),
                             "path": moved_to, "line": 1}},
            {"finding_id": keep_id, "declaration": {"status": "declaration_in_place"}},
            {"finding_id": rename_id, "anchor": {"status": "anchored", **anchor(renamed_at, 1)},
             "approvals": [{"path": str(issue), "answer": "approved"}],
             "declaration": {"status": "declaration_renamed", "declaration": declaration("fn", "old_name"),
                             "renamed": declaration("fn", "new_name"), "path": renamed_at, "line": 1}},
            {"finding_id": remove_id, "anchor": {"status": "anchored", **anchor(removed_from, 1)},
             "declaration": {"status": "declaration_removed", "declaration": declaration("enum", "Removed")}},
            {"finding_id": site.finding_id, "anchor": {"status": "anchored", **anchor(PARENT_FILE, 2)},
             "declaration": {"status": "finding_site"},
             "site_evidence": {"status": "unchanged", "site": {"path": PARENT_FILE, "line": 3},
                               "anchor": anchor(PARENT_FILE, 2)}},
        ]
        effect: dict[str, object] = {"kind": "follow_declarations", "tip": tip, "outcomes": claims,
                                     "finding_ids": [row["finding_id"] for row in claims]}
        return ledger, effect, (move_id, rename_id, remove_id, site.finding_id)

    def test_a_mixed_reply_rechecks_only_mutations_and_matches_the_ledger_writer(self) -> None:
        ledger, effect, mutations = self.mixed_follow()
        baseline = self.root / "reference.sqlite"
        style_ledger.backup_ledger(ledger.database, baseline)
        before = {row[0]: row for row in self.held_rows(ledger.database)}
        identities = tuple(map(style_reader.json_text, style_reader.json_list(effect["finding_ids"])))
        tip = style_reader.json_text(effect["tip"])
        with mock.patch.object(style_ledger, "_now", return_value="2026-12-05T15:00:00+00:00"):
            with style_ledger.Ledger(self.repo, baseline) as reference:
                reading = reference.follow_declarations(identities, tip, style_proposals.approved_decision)
            self.assertEqual(tuple(type(item) for item in reading.outcomes),
                             (style_ledger.DeclarationMoved, style_ledger.DeclarationInPlace, style_ledger.DeclarationRenamed,
                              style_ledger.DeclarationRemoved, style_ledger.FindingSite))
            context = style_next_adapter.EffectContext(ledger, self.repo)
            follow = ledger.follow_declarations
            with mock.patch.object(ledger, "follow_declarations", wraps=follow) as writer, ledger.selection_write():
                style_next_adapter.apply_effects(context, [effect])
            writer.assert_called_once()
            args = cast(tuple[dict[str, object], str, object], writer.call_args.args)
            self.assertEqual(tuple(args[0]), mutations)
        after = self.held_rows(ledger.database)
        self.assertEqual(after, self.held_rows(baseline))
        self.assertEqual({row[0] for row in after if before[row[0]] != row}, set(mutations))

    def test_follow_refuses_a_claim_missing_from_the_locked_read(self) -> None:
        ledger, effect, mutations = self.mixed_follow()
        context = style_next_adapter.EffectContext(ledger, self.repo)
        before = self.held_rows(ledger.database)
        read = ledger._proposal_declarations  # pyright: ignore[reportPrivateUsage]

        def without_last(ids: tuple[str, ...], at: str, approved: Callable[[Path], bool], *,
                         renamed: tuple[style_ledger.HeldFinding, ...] = (),
                         changes: dict[str, object] | None = None) -> style_ledger.DeclarationReading:
            reading = read(ids, at, approved, renamed=renamed, changes=changes)
            return replace(reading, outcomes=reading.outcomes[:-1])

        # In a selection, only the read under the write lock uses this function.
        with (mock.patch.object(ledger, "_proposal_declarations", side_effect=without_last) as locked,
              self.assertRaisesRegex(StaleSelection, "different follow candidates"), ledger.selection_write()):
            style_next_adapter.apply_effects(context, [effect])
        locked.assert_called_once()
        self.assertEqual(cast(tuple[object, ...], locked.call_args.args)[0], mutations)
        self.assertEqual(self.held_rows(ledger.database), before)

    def test_a_removed_rename_source_replays_without_a_declaration_anchor(self) -> None:
        ledger = self.ledger()
        path = "crates/alpha/src/rate_limit/quotas.rs"
        parent = "crates/alpha/src/rate_limit.rs"
        source = "pub fn check() {}"
        _ = self.commit_tip(ledger, {path: source + "\n"})
        _, (identity,) = self.hold_parent(ledger, ((1, source),), before="quotas.rs",
                                         after="Rename quotas.rs to github.rs.", path=path)
        tip = self.commit_tip(ledger, {path: None, parent: source + "\n"})
        declaration = {"status": "declaration_removed", "declaration": path}
        claim = {"finding_id": identity, "anchor": {"status": "needs_judgment"}, "declaration": declaration}
        effect = {"kind": "follow_declarations", "tip": tip, "outcomes": [claim], "finding_ids": [identity]}
        context = style_next_adapter.EffectContext(ledger, self.repo)
        with ledger.selection_write():
            style_next_adapter.apply_effects(context, [effect])
        withdrawn, = ledger.named_held((identity,))
        self.assertEqual((withdrawn.path, withdrawn.state),
                         (path, style_ledger.Withdrawn(style_ledger.NoDecision(), style_ledger.DeclarationGone(tip))))
        note_line = style_plan._note_line  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(note_line({"kind": "follow", "finding_id": identity, "rule": withdrawn.rule,
                                    "path": path, "line": 1, "tip": tip, "outcome": {"declaration": declaration}}),
                         f"withdraw {identity} {withdrawn.rule} {path}:1: {path} declaration gone at {tip[:7]}")

    def test_follow_refuses_a_stale_finding_without_writing(self) -> None:
        ledger, effect, (move_id, _, _, _) = self.mixed_follow()
        context = style_next_adapter.EffectContext(ledger, self.repo)
        with closing(sqlite3.connect(ledger.database)) as connection, connection:
            _ = connection.execute("UPDATE held_findings SET anchor_commit=? WHERE finding_id=?",
                                   (self.initial_tip, move_id))
        before = self.held_rows(ledger.database)
        with self.assertRaisesRegex(StaleSelection, f"follow proof for {move_id} changed"), ledger.selection_write():
            style_next_adapter.apply_effects(context, [effect])
        self.assertEqual(self.held_rows(ledger.database), before)

    def test_follow_reads_only_the_requested_finding_facts_on_a_cold_ledger(self) -> None:
        ledger, effect, (_, rename_id, _, _) = self.mixed_follow()
        tip = style_reader.json_text(effect["tip"])
        client = style_reader.ReaderClient(fixed_reader(self.root, "follow"))
        with (mock.patch.dict(os.environ, {"LC_ALL": "C"}),
              style_reader.use_client(client),
              mock.patch.object(style_reader, "read_blob_facts", wraps=style_reader.read_blob_facts) as facts,
              mock.patch.object(_rule_request, "read", wraps=_rule_request.read) as proofs,
              style_ledger.Ledger(self.repo, ledger.database) as cold):
            reading = cold.follow_declarations((rename_id,), tip, style_proposals.approved_decision)
        self.assertIsInstance(reading.outcomes[0], style_ledger.DeclarationRenamed)
        requested = {blob for call in facts.call_args_list for blob in cast(tuple[Path, tuple[str, ...]], call.args)[1]}
        self.assertEqual(requested, set())
        # Rust reads the source. Each follow request must name only the requested finding.
        snapshots = [cast(dict[str, object], cast(dict[str, object], call.kwargs)["request"]) for call in proofs.call_args_list
                     if cast(tuple[object, ...], call.args)[0] == "ticket_snapshot"]
        follows = [cast(tuple[str, ...], request["ids"]) for request in snapshots if request["operation"] == "follow"]
        self.assertEqual(set(follows), {(rename_id,)})

    def test_follow_validates_candidate_ids_and_keeps_the_legacy_read(self) -> None:
        ledger, effect, mutations = self.mixed_follow()
        context = style_next_adapter.EffectContext(ledger, self.repo)
        with self.assertRaisesRegex(StaleSelection, "candidate IDs"), ledger.selection_write():
            style_next_adapter.apply_effects(context, [{**effect, "finding_ids": list(mutations)}])
        legacy = {key: value for key, value in effect.items() if key != "outcomes"}
        follow = ledger.follow_declarations
        with mock.patch.object(ledger, "follow_declarations", wraps=follow) as writer, ledger.selection_write():
            style_next_adapter.apply_effects(context, [legacy])
        writer.assert_called_once_with(tuple(style_reader.json_list(effect["finding_ids"])), effect["tip"],
                                       style_proposals.approved_decision)


def without_approval(source: str) -> str:
    return "".join(line for line in source.splitlines(keepends=True) if not line.startswith("unit: "))


def decision_reads(store: Path | None, production: Path | None, *paths: Path,
                   source: style_next_adapter.DecisionSource = "scan") -> list[dict[str, str | None]]:
    return [{"path": str(path), "store": None if store is None else str(store),
             "production": None if production is None else str(production),
             "source": source, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            for path in sorted(paths)]


class DecisionReadTests(unittest.TestCase):
    def test_only_changed_decision_bytes_are_read_again(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            first, second = root / "first.md", root / "second.md"
            _ = first.write_bytes(b"first")
            _ = second.write_bytes(b"second")
            inputs = [style_next_adapter.DecisionInput(path, root, None, "scan") for path in (first, second)]
            reported = decision_reads(root, None, first, second)
            database = root / "ledger.sqlite"
            digests = style_next_adapter.DecisionDigests(database)
            with mock.patch.object(hashlib, "file_digest", wraps=hashlib.file_digest) as digest:
                self.assertTrue(style_next_adapter.decisions_match(reported, inputs, digests=digests))
                self.assertEqual(digest.call_count, 2)
                digests.save()
                digest.reset_mock()
                warm = style_next_adapter.DecisionDigests(database)
                self.assertTrue(style_next_adapter.decisions_match(reported, inputs, digests=warm))
                digest.assert_not_called()

                replacement = root / "replacement.md"
                _ = replacement.write_bytes(b"closed")
                before = second.stat()
                os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
                _ = replacement.replace(second)
                changed = style_next_adapter.DecisionDigests(database)
                self.assertFalse(style_next_adapter.decisions_match(reported, inputs, digests=changed))
                digest.assert_called_once()

    def test_paths_normalize_without_resolving_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / "decision.md"
            _ = target.write_bytes(b"---\r\nstatus: open\r\n---\r\n")
            link = root / "link.md"
            link.symlink_to(target)
            subfolder = root / "subfolder"
            subfolder.mkdir()
            production = root / "production.md"
            inputs = [style_next_adapter.DecisionInput(subfolder / ".." / link.name, root, production, "scan")]
            self.assertTrue(style_next_adapter.decisions_match(decision_reads(root, production, link), inputs))
            self.assertFalse(style_next_adapter.decisions_match(decision_reads(root, production, target), inputs))


class RefusedAssignmentTests(StylePlanFixture):
    def reply_observation(self, ledger: style_ledger.Ledger) -> dict[str, object]:
        observed = style_next_adapter.live_observation(self.repo, ledger, "main", "demo-style-names")
        revision = observed.ledger_revision
        assert isinstance(revision, PresentLedgerRevision)
        return {"main_tip": observed.main_tip, "synced_tip": observed.synced_tip, "unit_tip": observed.unit_tip,
                "rule_pins": dict(observed.rule_pins), "ledger_revision": revision.value}

    def test_resume_at_capacity_with_unread_decisions(self) -> None:
        rule = self.rule("read")
        issue = self.approved_decision(rule, (), "rename")
        unit = ticket_owner_id("names")
        self.sync()
        with self.ledger() as ledger:
            ledger.ticket_add("1", unit, "read", "names", "crates/alpha", [self.sources[0]], [rule])
            ledger.ticket_assign("1", "demo-style-names")
        self.seed_sync_wait()

        def select(_command: str, _repo: Path, _database: Path, _unit: str,
                   state: style_next_adapter.SelectionState) -> dict[str, object]:
            self.assertIsInstance(state.board, style_next_adapter.BoardNotRead)
            with self.ledger() as ledger:
                return {"status": "resume", "ticket": "1", "observed": self.reply_observation(ledger),
                        "decisions_read": [], "effects": [{"kind": "clear_sync_wait", "unit": unit}]}

        with mock.patch.object(style_next_adapter, "run_cargo_style", side_effect=select):
            code, output, errors = self.run_next()

        self.assertEqual(code, 0, errors)
        self.assertEqual(output, "resume 1\n")
        self.assertEqual(self.sync_wait_rows(), [])
        self.assertTrue(issue.is_file())

    def test_merge_wait_after_selection_reports_the_ticket_and_reason(self) -> None:
        self.style_units(tuple(replace(row, open_tickets=2) if row.unit == "names" else row
                               for row in DEFAULT_STYLE_ASSIGNMENTS))
        ticket = self.verification_ticket()
        issue = self.approved_decision(self.rule("decision"), (), "rename")
        reason = "no disjoint ticket available"
        with self.ledger() as ledger:
            reply: dict[str, object] = {
                "status": "merge_wait", "ticket": ticket, "checkpoint": self.tip, "reason": reason,
                "observed": self.reply_observation(ledger), "changed": {"status": "known", "paths": []},
                "decisions_read": decision_reads(issue.parent, self.doc, issue), "effects": [],
            }
        with mock.patch.object(style_next_adapter, "run_cargo_style", return_value=reply):
            self.assertEqual(self.run_next(), (5, f"waiting for merge: {ticket} checkpointed at {self.tip[:7]}; {reason}\n", ""))

    def test_waits_check_decisions_at_the_same_stage_as_rust(self) -> None:
        rule = self.rule("read")
        issue = self.approved_decision(rule, (), "rename")
        unit = ticket_owner_id("names")
        self.sync()
        reported = decision_reads(issue.parent, self.doc, issue)
        known: dict[str, object] = {"status": "known", "paths": []}
        unknown = {"status": "unknown", "reason": "branch point cannot be resolved"}
        wait = [{"kind": "wait_for_sync", "unit": unit}]
        merge: dict[str, object] = {"status": "merge_wait", "ticket": "1", "checkpoint": self.tip,
                                    "reason": "two waiting checkpoints", "changed": {"status": "unread"}}
        sync_wait = {"status": "sync_wait", "unclassified": 0, "changed": known, "effects": wait}
        unavailable: dict[str, object] = {"status": "unavailable", "changed": known,
                                          "prerequisite": {"kind": "board", "reason": "board down"}}
        cases: tuple[tuple[str, dict[str, object], int], ...] = (
            ("merge wait before selection", merge, 5),
            ("merge wait with unknown main changes", {**merge, "changed": unknown, "reason": "footprint unknown"}, 5),
            ("merge wait before selection with extra reads", {**merge, "decisions_read": reported}, 2),
            ("initial board unavailable", unavailable, 4),
            ("second board unavailable", {**unavailable, "effects": wait, "decisions_read": reported}, 4),
            ("main changes unknown", {**sync_wait, "changed": unknown, "reason": "touched set unknown"}, 3),
            ("pending sync", {**sync_wait, "reason": "queued main sync"}, 3),
            ("main moved", {**sync_wait, "reason": "main moved while tickets are assigned",
                            "effects": [{"kind": "write_pending_sync", "target": self.tip}, *wait]}, 3),
            ("selection found no work", {**sync_wait, "reason": "", "decisions_read": reported}, 3),
        )
        for name, fields, expected_code in cases:
            with self.subTest(name=name):
                with self.ledger() as ledger:
                    reply: dict[str, object] = {
                        "observed": self.reply_observation(ledger), "decisions_read": [], "effects": [], **fields,
                    }
                with (mock.patch.object(style_next_adapter, "run_cargo_style", return_value=reply),
                      mock.patch.object(style_next_adapter, "apply_effects")):
                    code, _, errors = self.run_next()
                self.assertEqual(code, expected_code, errors)
                if expected_code == 2:
                    self.assertIn("stale selection: cargo style decision reads differ from the current inputs", errors)
                else:
                    self.assertEqual(errors, "")

    def test_refused_rust_assignment_skips_the_ticket_and_selects_other_work(self) -> None:
        rule = self.rule("read")
        probe, gauge = "crates/alpha/src/probe.rs", "crates/alpha/src/gauge.rs"
        issue = self.file_rename_decision(rule, ((probe, "Rename probe.rs to frame_log.rs and rename its tests too."),))
        unit = ticket_owner_id("names")
        with self.ledger() as ledger:
            finding, = ledger.proposal_findings(issue)
            ledger.ticket_add("1", unit, "proposal", "names", "crates/alpha", [probe], [rule],
                              proposal=str(issue), finding_ids=(finding.finding_id,))
            ledger.ticket_add("2", unit, "read", "names", "crates/alpha", [gauge], [rule])

        revisions: list[object] = []

        def select(*_args: object) -> dict[str, object]:
            with self.ledger() as ledger:
                observed = self.reply_observation(ledger)
                retries = bool(revisions)
                revisions.append(observed["ledger_revision"])
                ticket = "2" if retries else "1"
                effects = [{"kind": "ticket_assign", "ticket": ticket, "branch": "demo-style-names"}]
                phase: dict[str, object] = {}
                if retries:
                    self.assertEqual(ledger.ticket_get("1")["state"], "dropped")
                    self.assertIsInstance(ledger.named_held((finding.finding_id,))[0].build_ticket,
                                          style_ledger.NoBuildTicket)
                    phase = {"rule_texts": [{"rule": rule, "blob": finding.rule_blob}],
                             "read_windows": {gauge: [{"start": 1, "end": 1}]},
                             "proposal_cells": [], "finding_needs": {}, "held_findings": [], "waived_findings": [],
                             "crate_targets": "library", "review_scope": "production"}
                else:
                    effects.append({"kind": "start", "issue": str(issue)})
                return {"observed": observed, "status": "selected", "unclassified": 0, "ticket": {"id": ticket, "phase": phase},
                        "decisions_read": decision_reads(issue.parent, self.doc, issue), "effects": effects}

        with (mock.patch.object(style_next_adapter, "run_cargo_style", side_effect=select) as rust_select,
              mock.patch.object(style_proposals, "proposal_command") as proposal_command):
            code, output, errors = self.run_next()
        self.assertEqual(code, 0, errors)
        self.assertEqual(rust_select.call_count, 2)
        self.assertNotEqual(revisions[0], revisions[1])
        proposal_command.assert_not_called()
        self.assertIn(f"skipped 1: {finding.finding_id}: cannot parse all file renames in {probe}\n", output)
        with self.ledger() as ledger:
            self.assertEqual(ledger.ticket_get("1")["state"], "dropped")
            self.assertEqual(ledger.ticket_get("2")["state"], "assigned")
        self.assertEqual([match.group("id") for match in style_plan.PHASE.finditer(self.plan.read_text())], ["2"])

    def test_rust_does_not_create_the_same_refused_work_twice(self) -> None:
        rule = self.rule("read")
        probe = "crates/alpha/src/probe.rs"
        issue = self.file_rename_decision(rule, ((probe, "Rename probe.rs to frame_log.rs and rename its tests too."),))
        unit = ticket_owner_id("names")
        with self.ledger() as ledger:
            finding, = ledger.proposal_findings(issue)
            first = int(ledger.next_ticket_id()) + 1

        def reply(number: int) -> dict[str, object]:
            identity = str(number)
            with self.ledger() as ledger:
                observed = self.reply_observation(ledger)
            row = {"id": identity, "unit": unit, "kind": "proposal", "family": "names", "crate": "crates/alpha",
                   "files": [probe], "rules": [rule], "rule": "", "sites": [], "cells": [], "proposal": str(issue),
                   "finding_ids": [finding.finding_id], "rule_blobs": {rule: finding.rule_blob}}
            return {"observed": observed, "status": "selected", "unclassified": 0, "ticket": {"id": identity},
                    "decisions_read": decision_reads(issue.parent, self.doc, issue), "effects": [
                        {"kind": "advance_ticket_counter", "value": number}, {"kind": "ticket_add", "row": row},
                        {"kind": "ticket_assign", "ticket": identity, "branch": "demo-style-names"},
                    ]}

        numbers = iter((first, first + 1))

        def select(*_args: object) -> dict[str, object]:
            return reply(next(numbers))

        with mock.patch.object(style_next_adapter, "run_cargo_style", side_effect=select):
            code, output, errors = self.run_next()
        self.assertEqual(code, 3, errors)
        reason = f"skipped {first}: {finding.finding_id}: cannot parse all file renames in {probe}"
        self.assertIn(f"waiting for sync: cargo style selected the same refused work again ({reason})\n", output)
        with self.ledger() as ledger:
            self.assertEqual(ledger.ticket_get(str(first))["state"], "dropped")
            self.assertEqual(ledger.next_ticket_id(), str(first + 1))
        self.assertEqual(list(style_plan.PHASE.finditer(self.plan.read_text())), [])


class InstalledBinaryTests(StylePlanFixture):
    def ledger_revision_row(self, database: Path) -> tuple[int, int]:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            row, = cast(list[tuple[int, int]], connection.execute("SELECT id,revision FROM ledger_revision").fetchall())
        return row

    def assert_changed_approvals_refuse(self, paths: tuple[Path, ...], change: Callable[[], None],
                                        effects: list[dict[str, object]], notes: list[dict[str, object]], *,
                                        file_finding: Callable[[], None] = lambda: None) -> None:
        def select(command: str, repo: Path, database: Path, unit: str,
                   state: style_next_adapter.SelectionState) -> dict[str, object]:
            self.assertEqual(command, "next")
            file_finding()
            with style_ledger.Ledger(repo, database) as ledger:
                observed = style_next_adapter.live_observation(repo, ledger, state.branch_point, state.unit.branch)
            reads = decision_reads(style_config.proposals_folder(self.doc), self.doc, *paths)
            change()
            self.assertEqual(unit, state.unit.staff_id)
            revision = observed.ledger_revision
            assert isinstance(revision, PresentLedgerRevision)
            return {"status": "resume", "ticket": "1", "effects": effects, "notes": notes, "decisions_read": reads,
                    "observed": {"main_tip": observed.main_tip, "synced_tip": observed.synced_tip,
                                 "unit_tip": observed.unit_tip, "rule_pins": dict(observed.rule_pins),
                                 "ledger_revision": {"revision": revision.value}}}

        with (mock.patch.object(style_next_adapter, "run_cargo_style", side_effect=select) as selector,
              mock.patch.object(style_next_adapter, "apply_effects", wraps=style_next_adapter.apply_effects) as publish):
            code, _, errors = self.run_next()
        self.assertEqual(code, 2, errors)
        self.assertIn("style_plan: stale selection: cargo style decision reads differ from the current inputs", errors)
        selector.assert_called_once()
        publish.assert_not_called()

    def tracked_finding(self, rule: str, path: str, kind: style_ledger.FindingKind, old: str, new: str) -> str:
        with self.ledger() as ledger:
            blob = next(item.blob for item in rules.load_rules(self.repo) if item.rule_id == rule)
            text = (self.repo / path).read_text().splitlines()[0]
            ticket = ledger.next_ticket_id()
            ledger.ticket_add(ticket, ticket_owner_id("names"), "read", "names", "crates/alpha", [path], [rule])
            ledger.ticket_assign(ticket, "demo-style-names")
            _ = ledger.ticket_base(ticket)
            finding = ledger.hold(rule, path, 1, text, kind, old, new, blob, ticket)
            ledger.ticket_drop(ticket)
            self.assertIsInstance(ledger.finding_anchor(finding), style_ledger.FindingAnchor)
            return finding.finding_id

    def test_mac_follow_reads_before_the_selection_write(self) -> None:
        rule = self.rule("read")
        record = staff.snapshot()
        config = style_config.config_for_unit("names", record)
        row = next(row for row in unit_files.unit_worktrees(self.doc) if row.unit == "names")
        for index, claimed in enumerate((True, False)):
            path = self.sources[index]
            self.write(path, "pub fn old() {}\n")
            self.commit_to_every_checkout()
            issue = self.approved_decision(rule, (), "rename", name=f"rename-{index}")
            identity = self.tracked_finding(rule, path, "rename", "old", "fresh")
            with self.ledger() as ledger:
                ledger.file_held(identity, issue)
                finding, = ledger.named_held((identity,))
                anchor = ledger.finding_anchor(finding)
                assert isinstance(anchor, style_ledger.FindingAnchor)
            self.write(path, "pub fn fresh() {}\n")
            self.commit_to_every_checkout()
            approved = proposal_issue.read_proposal(issue)
            proposals = {str(issue): supplied(approved)}
            _ = issue.write_text(without_approval(issue.read_text()))
            effect: dict[str, object] = {"kind": "follow_declarations", "tip": self.tip, "finding_ids": [identity]}
            if claimed:
                old = {"keyword": "fn", "name": "old", "owner": {"kind": "module_item"}}
                effect["outcomes"] = [{
                    "finding_id": identity, "anchor": {"status": "anchored", "commit": anchor.commit,
                                                        "path": anchor.path, "line": anchor.line},
                    "approvals": [{"path": str(issue), "answer": "approved"}],
                    "declaration": {"status": "declaration_renamed", "declaration": old,
                                    "renamed": {**old, "name": "fresh"}, "path": path, "line": 1},
                }]
            reply: dict[str, object] = {"status": "no_work", "effects": [effect], "decisions_read": []}
            with self.ledger() as ledger:
                refill = style_plan.RustRefill(ledger, row, config, self.doc, self.plan, self.repo,
                                              self.plan.read_text(), frozenset(), 1)
                observed = style_next_adapter.live_observation(self.repo, ledger, config.route.branch_point, row.branch)

                def natedev(_script: str, arguments: list[str]) -> subprocess.CompletedProcess[str]:
                    with closing(sqlite3.connect(ledger.database, timeout=0)) as other:
                        _ = other.execute("BEGIN IMMEDIATE")
                    key = staff.owner_path(issue)
                    answer = ({key: supplied(approved)} if arguments[0] == "all" else
                              {key: approved.fields} if key in arguments else {})
                    return subprocess.CompletedProcess(arguments, 0, json.dumps(answer), "")

                publish = style_plan._publish_rust_reply  # pyright: ignore[reportPrivateUsage]
                with (mock.patch.object(staff, "is_owner", return_value=False),
                      mock.patch.object(staff, "authority_snapshot", return_value=record),
                      mock.patch.object(staff, "owner_read", new=natedev)):
                    context = style_next_adapter.EffectContext(ledger, row.worktree)
                    with self.assertRaisesRegex(StaleSelection, "no proposal answer"), ledger.selection_write():
                        style_next_adapter.apply_effects(context, [effect])
                    self.assertEqual(publish(refill, reply, observed, proposals), style_plan.WaitingForSync(0))
                built, = ledger.named_held((identity,))
                self.assertEqual(built.state, style_ledger.Built(issue))

    def test_no_question_goes_to_natedev_while_the_mac_holds_the_lock(self) -> None:
        """A second writer gets the ledger lock while close, start, refresh and renumber wait for natedev."""
        rule = self.rule("read")
        self.sync()
        issue = self.approved_decision(rule, (), "rename")
        record = staff.snapshot()
        config = style_config.config_for_unit("names", record)
        row = next(row for row in unit_files.unit_worktrees(self.doc) if row.unit == "names")
        proposals = {str(issue): supplied(proposal_issue.read_proposal(issue))}
        effects: tuple[tuple[dict[str, object], str], ...] = (
            ({"kind": "close", "issue": str(issue), "reason": "resolved"}, "close"),
            ({"kind": "start", "issue": str(issue)}, "start"),
            ({"kind": "refresh", "issue": str(issue), "parent": "names"}, "refresh"),
            ({"kind": "renumber"}, "renumber"),
        )
        for effect, question in effects:
            with self.subTest(effect=question), self.ledger() as ledger:
                refill = style_plan.RustRefill(ledger, row, config, self.doc, self.plan, self.repo,
                                              self.plan.read_text(), frozenset(), 1)
                observed = style_next_adapter.live_observation(self.repo, ledger, config.route.branch_point, row.branch)
                reply: dict[str, object] = {"status": "no_work", "effects": [effect], "decisions_read": []}
                questions: list[str] = []

                def ask(name: str) -> None:
                    with closing(sqlite3.connect(ledger.database, timeout=0)) as second_writer:
                        _ = second_writer.execute("BEGIN IMMEDIATE")
                    questions.append(name)

                def command(name: str, *_arguments: str) -> None:
                    ask(name)

                def refresh(_writer: style_proposals.DecisionWriter, _issue: Issue) -> None:
                    ask("refresh")

                def staff_record() -> staff.StaffSnapshot:
                    ask("staff")
                    return record

                def proposal_answer(_script: str, arguments: list[str]) -> subprocess.CompletedProcess[str]:
                    ask("proposals")
                    key = staff.owner_path(issue)
                    current = proposal_issue.read_proposal(issue)
                    answer = {key: supplied(current)} if arguments[0] == "all" else {key: current.fields}
                    return subprocess.CompletedProcess(arguments, 0, json.dumps(answer), "")

                publish = style_plan._publish_rust_reply  # pyright: ignore[reportPrivateUsage]
                with (mock.patch.object(staff, "is_owner", return_value=False),
                      mock.patch.object(staff, "authority_snapshot", new=staff_record),
                      mock.patch.object(staff, "owner_read", new=proposal_answer),
                      mock.patch.object(style_proposals, "proposal_command", new=command),
                      mock.patch.object(style_proposals.DecisionWriter, "refresh", new=refresh),
                      mock.patch.object(style_proposals, "renumber", new=lambda: ask("renumber"))):
                    _ = publish(refill, reply, observed, proposals)
                self.assertIn(question, questions)

    def test_no_list_change_follows_a_failed_commit(self) -> None:
        ledger = self.ledger()
        context = style_next_adapter.EffectContext(ledger, self.repo)
        effects = [{"kind": "wait_for_sync", "unit": ticket_owner_id("names")}, {"kind": "renumber"}]

        @contextmanager
        def failed_commit() -> Generator[None]:
            yield
            raise sqlite3.OperationalError("disk I/O error")

        with (mock.patch.object(style_proposals, "renumber") as renumber,
              mock.patch.object(ledger, "selection_write", new=failed_commit),
              self.assertRaisesRegex(sqlite3.OperationalError, "disk I/O error"),
              style_next_adapter.effects_write(context)):
            style_next_adapter.apply_effects(context, effects)
        renumber.assert_not_called()

    def test_no_list_change_follows_a_rollback_during_the_effects(self) -> None:
        ledger = self.ledger()
        context = style_next_adapter.EffectContext(ledger, self.repo)

        def interrupted(_unit: str) -> None:
            # After an interrupt or a full disk, SQLite ends the full transaction.
            ledger._connection.rollback()  # pyright: ignore[reportPrivateUsage]
            raise sqlite3.OperationalError("interrupted")

        with (mock.patch.object(style_proposals, "renumber") as renumber,
              mock.patch.object(ledger, "wait_for_sync", new=interrupted),
              self.assertRaises(sqlite3.OperationalError),
              style_next_adapter.effects_write(context)):
            style_next_adapter.apply_effects(context, [
                {"kind": "renumber"}, {"kind": "wait_for_sync", "unit": ticket_owner_id("names")}])
        renumber.assert_not_called()

    def test_a_decision_with_a_finding_filed_after_the_lock_stays_open(self) -> None:
        rule = self.rule("read")
        self.proposals_field(self.root)
        self.sync()
        issue = self.held_proposal(rule, self.sources[0])
        ledger = self.ledger()
        context = style_next_adapter.EffectContext(ledger, self.repo)
        with (mock.patch.object(style_proposals, "proposal_command") as command,
              style_next_adapter.effects_write(context)):
            style_next_adapter.apply_effects(context, [{"kind": "close", "issue": str(issue), "reason": "resolved"}])
        command.assert_not_called()
        self.assertEqual(context.kept_open, {issue})

    def test_a_finding_filed_during_selection_gains_approval(self) -> None:
        rule = self.rule("read")
        path = self.sources[0]
        self.write(path, "pub fn old() {}\n")
        self.commit_to_every_checkout()
        issue = self.approved_decision(rule, (), "rename")
        approved = issue.read_text()
        _ = issue.write_text(without_approval(approved))
        identity = self.tracked_finding(rule, path, "rename", "old", "fresh")
        self.write(path, "pub fn fresh() {}\n")
        self.commit_to_every_checkout()

        def file_finding() -> None:
            with self.ledger() as ledger:
                ledger.file_held(identity, issue)
                before = ledger.declaration_reading((identity,), style_proposals.approved_decision)
                self.assertIsInstance(before.outcomes[0], style_ledger.RenameAwaitingApproval)

        def change() -> None:
            _ = issue.write_text(approved)

        self.assert_changed_approvals_refuse((issue,), change, [], [], file_finding=file_finding)
        with self.ledger() as ledger:
            renamed, = ledger.named_held((identity,))
            self.assertIsInstance(renamed.state, style_ledger.Filed)

    def test_an_approval_change_discards_the_close_for_a_skipped_withdrawal(self) -> None:
        rule = self.rule("read")
        path = self.sources[0]
        renamed_path = self.sources[1]
        self.write(path, "pub enum Removed { One, Two }\n")
        self.write("crates/alpha/src/removal_twin.rs", "pub enum Removed { One, Two }\n")
        self.write(renamed_path, "pub fn old() {}\n")
        self.commit_to_every_checkout()
        issue = self.approved_decision(rule, (), "restructure")
        source = issue.read_text()
        body = "<!-- style-decision:start -->\nParent: style\n<!-- style-decision:end -->\n"
        _ = issue.write_text(source + body)
        another = self.approved_decision(rule, (), "rename", name="another-decision")
        identity = self.tracked_finding(rule, path, "restructure", "change the cases", "use a type")
        rename_id = self.tracked_finding(rule, renamed_path, "rename", "old", "fresh")
        identities = (identity, rename_id)
        with self.ledger() as ledger:
            ledger.file_held(identity, issue)
            ledger.file_held(rename_id, another)
        (self.repo / path).unlink()
        self.write(renamed_path, "pub fn fresh() {}\n")
        self.commit_to_every_checkout()
        with self.ledger() as ledger:
            before = ledger.declaration_reading(identities, style_proposals.approved_decision)
            removed, renamed = before.outcomes
            self.assertIsInstance(removed, style_ledger.DeclarationRemoved)
            self.assertIsInstance(renamed, style_ledger.DeclarationRenamed)
            anchors = tuple(ledger.finding_anchor(outcome.finding) for outcome in before.outcomes)

        def anchor_value(anchor: style_ledger.FindingAnchor | style_ledger.NeedsJudgment) -> dict[str, object]:
            assert isinstance(anchor, style_ledger.FindingAnchor)
            return {"status": "anchored", "commit": anchor.commit, "path": anchor.path, "line": anchor.line}

        def change() -> None:
            _ = another.write_text(without_approval(another.read_text()))
            _ = issue.write_text(source)

        owner = {"kind": "module_item"}
        old = {"keyword": "fn", "name": "old", "owner": owner}
        effects: list[dict[str, object]] = [
            {"kind": "follow_declarations", "tip": self.tip, "finding_ids": list(identities), "outcomes": [
                {"finding_id": identity, "anchor": anchor_value(anchors[0]), "declaration": {
                    "status": "declaration_removed", "declaration": {"keyword": "enum", "name": "Removed", "owner": owner},
                }},
                {"finding_id": rename_id, "anchor": anchor_value(anchors[1]),
                 "approvals": [{"path": str(another), "answer": "approved"}], "declaration": {
                     "status": "declaration_renamed", "declaration": old, "renamed": {**old, "name": "fresh"},
                     "path": renamed_path, "line": 1,
                 }},
            ]},
            {"kind": "close", "issue": str(issue), "reason": "removed"},
        ]
        self.assert_changed_approvals_refuse((issue, another), change, effects,
                                             [{"kind": "decision_close", "issue": str(issue), "reason": "removed"}])
        self.assertEqual(issue.read_text(), source)
        with self.ledger() as ledger:
            kept = {finding.finding_id: finding for finding in ledger.named_held(identities)}
        self.assertEqual(kept[identity].path, path)
        self.assertIsInstance(kept[identity].state, style_ledger.Filed)
        self.assertIsInstance(kept[rename_id].state, style_ledger.Filed)

    def test_a_changed_close_reason_for_an_issue_with_only_withdrawn_findings_refuses_the_reply(self) -> None:
        rule = self.rule("read")
        removed_path, renamed_path = self.sources[:2]
        self.write(removed_path, "pub enum Removed { One, Two }\n")
        self.write("crates/alpha/src/removal_twin.rs", "pub enum Removed { One, Two }\n")
        self.write(renamed_path, "pub fn old() {}\n")
        self.commit_to_every_checkout()
        source = self.approved_decision(rule, (), "restructure")
        issue = self.root / "legacy-decisions" / source.name
        issue.parent.mkdir()
        _ = source.rename(issue)
        approved = self.approved_decision(rule, (), "rename", name="rename-decision")
        removed_id = self.tracked_finding(rule, removed_path, "restructure", "change the cases", "use a type")
        rename_id = self.tracked_finding(rule, renamed_path, "rename", "old", "fresh")
        with self.ledger() as ledger:
            ledger.file_held(removed_id, issue)
            ledger.file_held(rename_id, approved)
        (self.repo / removed_path).unlink()
        self.write(renamed_path, "pub fn fresh() {}\n")
        self.commit_to_every_checkout()
        with self.ledger() as ledger:
            _ = ledger.follow_declarations((removed_id,), self.tip, style_proposals.approved_decision)
            withdrawn, = ledger.proposal_findings(issue)
            self.assertIsInstance(withdrawn.state, style_ledger.Withdrawn)
            close, = style_proposals._withdrawal_plan(ledger, {}).closes  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(close.issue, issue)

        old_text = issue.read_text().replace("status: open\n", "status: open\nreason: earlier reason\n", 1)
        _ = issue.write_text(old_text)
        changed_text = old_text.replace("reason: earlier reason\n", "reason: revised reason\n", 1)

        def change() -> None:
            _ = issue.write_text(changed_text)

        effect: dict[str, object] = {"kind": "close", "issue": str(issue), "reason": close.reason}
        note: dict[str, object] = {"kind": "decision_close", "issue": str(issue), "reason": close.reason}
        self.assert_changed_approvals_refuse((issue, approved), change, [effect], [note])
        self.assertEqual(issue.read_text(), changed_text)
        with self.ledger() as ledger:
            renamed, = ledger.named_held((rename_id,))
            self.assertIsInstance(renamed.state, style_ledger.Filed)

    def test_decision_paths_must_match_before_the_adapter_applies_effects(self) -> None:
        rule = self.rule("read")
        issue = self.approved_decision(rule, (), "rename")
        extra = self.root / "extra.md"
        _ = extra.write_bytes(issue.read_bytes())
        self.sync()
        self.finish_judging()
        cases: tuple[tuple[str, dict[str, object], bool], ...] = (
            ("missing path", {"decisions_read": []}, False),
            ("extra path", {"decisions_read": decision_reads(issue.parent, self.doc, issue, extra)}, False),
            ("absent field", {}, False),
            ("matching paths", {"decisions_read": decision_reads(issue.parent, self.doc, issue)}, True),
        )
        for name, fields, matches in cases:
            with self.subTest(name=name):
                self.check_decision_reply(fields, matches=matches)

    def check_decision_reply(self, fields: dict[str, object], *, matches: bool = False,
                             change: Callable[[], None] = lambda: None,
                             error: str = "decision reads differ from the current inputs") -> None:
        pending = style_ledger.publication_path(self.unit, "pending-sync")
        resolver = session_staff.RowResolver(staff.snapshot())
        config = style_config.config_for_unit("names", resolver.record)
        row = next(row for row in unit_files.unit_worktrees(self.doc) if row.unit == "names")

        def refill() -> style_plan.NextPhase:
            return style_plan._next_phase(  # pyright: ignore[reportPrivateUsage]
                row, self.plan, self.repo, style_plan.NoWorkerDispatch(), resolver, config)

        board = berth_board.BoardUnavailable("test board unavailable")

        def select(_command: str, repo: Path, database: Path, _unit: str,
                   state: style_next_adapter.SelectionState) -> dict[str, object]:
            with style_ledger.Ledger(repo, database) as ledger:
                observed = style_next_adapter.live_observation(repo, ledger, state.branch_point, state.unit.branch)
            revision = observed.ledger_revision
            assert isinstance(revision, PresentLedgerRevision)
            change()
            return {"status": "resume", "ticket": "1", **fields,
                    "effects": [{"kind": "write_pending_sync", "target": self.tip}],
                    "observed": {"main_tip": observed.main_tip, "synced_tip": observed.synced_tip,
                                 "unit_tip": observed.unit_tip, "rule_pins": dict(observed.rule_pins),
                                 "ledger_revision": {"revision": revision.value}}}

        with (mock.patch.object(style_next_adapter, "run_cargo_style", side_effect=select) as reader,
              mock.patch.object(berth_board, "read_board", return_value=board) as board_read):
            if matches:
                result = refill()
                self.assertEqual(result, style_plan.Resumed("1"))
                self.assertEqual(pending.read_text(), self.tip + "\n")
            else:
                reason = error if "decisions_read" in fields else "cargo style next omitted its decision reads"
                with self.assertRaisesRegex(StaleSelection, reason):
                    _ = refill()
                self.assertFalse(pending.exists())
        reader.assert_called_once()
        board_read.assert_called_once()

    def test_a_decision_scan_error_reports_the_reason(self) -> None:
        self.proposals_field(self.root / "proposals")
        self.sync()
        with mock.patch.object(style_plan, "_refill_decisions", side_effect=OSError("cannot read proposal folder")):
            self.check_decision_reply({"decisions_read": []},
                                      error="cannot verify cargo style decision reads: cannot read proposal folder")

    def test_an_archive_directory_that_becomes_a_symlink_refuses_the_reply(self) -> None:
        rule = self.rule("read")
        issue = self.approved_decision(rule, (), "rename")
        store = issue.parent
        folder = store / "archive" / "older"
        folder.mkdir(parents=True)
        archived = issue.rename(folder / issue.name)
        identity = self.tracked_finding(rule, self.sources[0], "rename", "value", "fresh")
        with self.ledger() as ledger:
            ledger.file_held(identity, archived)
        self.sync()
        self.assertEqual([decision.path for decision in style_proposals.approved_decisions(store, "names")], [archived])

        def change() -> None:
            target = folder.rename(self.root / "old-issues")
            folder.symlink_to(target, target_is_directory=True)
            self.assertEqual(style_proposals.approved_decisions(store, "names"), ())

        self.check_decision_reply({"decisions_read": decision_reads(store, self.doc, archived)}, change=change)

    def test_reassigned_stores_with_the_same_paths_and_bytes_refuse_the_reply(self) -> None:
        rule = self.rule("read")
        issue = self.approved_decision(rule, (), "rename")
        store = issue.parent
        former = self.root / "former-issues"
        former.mkdir()
        other_issue = former / "other.md"
        _ = other_issue.write_bytes(issue.read_bytes())
        other_doc = self.repo / "docs/product-production.md"
        other_text = other_doc.read_text()
        _ = other_doc.write_text(other_text + f"- **Proposals:** {former}\n")
        self.sync()
        self.assertEqual([decision.path for decision in style_proposals.approved_decisions(store, "names")], [issue])

        def change() -> None:
            _ = self.doc.write_text(self.doc.read_text().replace(str(store), str(former)))
            _ = other_doc.write_text(other_text + f"- **Proposals:** {store}\n")
            self.assertEqual([decision.path for decision in style_proposals.approved_decisions(former, "names")], [other_issue])

        reads = decision_reads(store, self.doc, issue) + decision_reads(former, other_doc, other_issue)
        self.check_decision_reply({"decisions_read": reads}, change=change)

    def test_a_dangling_markdown_symlink_refuses_the_reply(self) -> None:
        rule = self.rule("read")
        issue = self.approved_decision(rule, (), "rename")
        link = issue.with_name("link.md")
        link.symlink_to(issue)
        self.sync()
        reads = decision_reads(issue.parent, self.doc, issue, link)

        def change() -> None:
            link.unlink()
            link.symlink_to("missing.md")

        self.check_decision_reply({"decisions_read": reads}, change=change)

    def test_a_file_named_dot_md_refuses_the_reply(self) -> None:
        rule = self.rule("read")
        issue = self.approved_decision(rule, (), "rename")
        self.sync()

        def change() -> None:
            _ = issue.with_name(".md").write_bytes(issue.read_bytes())

        self.check_decision_reply({"decisions_read": decision_reads(issue.parent, self.doc, issue)}, change=change)

    def test_a_direct_read_cannot_replace_a_store_scan(self) -> None:
        rule = self.rule("read")
        proposal = self.approved_decision(rule, (), "rename")
        issue = proposal.rename(proposal.with_name(".md"))
        path = self.sources[0]
        finding = self.tracked_finding(rule, path, "rename", "value", "fresh")
        self.sync()
        with self.ledger() as ledger:
            ledger.file_held(finding, issue)
            ticket = ledger.next_ticket_id()
            ledger.ticket_add(ticket, ticket_owner_id("names"), "proposal", "names", "crates/alpha", [path], [rule],
                              proposal=str(issue), finding_ids=(finding,))

        direct = decision_reads(issue.parent, self.doc, issue, source="direct")
        self.check_decision_reply({"decisions_read": direct})
        scanned = decision_reads(issue.parent, self.doc, issue)
        self.check_decision_reply({"decisions_read": scanned}, matches=True)

    def test_a_store_without_a_production_document_accepts_null(self) -> None:
        rule = self.rule("read")
        local = self.approved_decision(rule, (), "rename")
        former = self.root / "former-issues"
        former.mkdir()
        issue = former / "decision.md"
        _ = issue.write_bytes(local.read_bytes())
        registry = record_store.state_root() / "review-folders" / ".unowned" / "proposal.json"
        registry.parent.mkdir(parents=True)
        _ = registry.write_text(json.dumps([str(former)]))
        self.sync()

        reads = decision_reads(local.parent, self.doc, local)
        self.check_decision_reply({"decisions_read": reads + decision_reads(former, self.doc, issue)})
        self.check_decision_reply({"decisions_read": reads + decision_reads(former, None, issue)}, matches=True)

    def test_queued_decision_outside_stores_compares_the_bytes(self) -> None:
        rule = self.rule("read")
        proposal = self.approved_decision(rule, (), "rename")
        folder = self.root / "unregistered-decisions"
        folder.mkdir()
        issue = proposal.rename(folder / proposal.name)
        path = self.sources[0]
        finding = self.tracked_finding(rule, path, "rename", "value", "fresh")
        self.sync()
        with self.ledger() as ledger:
            ledger.file_held(finding, issue)
            ticket = ledger.next_ticket_id()
            ledger.ticket_add(ticket, ticket_owner_id("names"), "proposal", "names", "crates/alpha", [path], [rule],
                              proposal=str(issue), finding_ids=(finding,))

        def change() -> None:
            _ = issue.write_bytes(issue.read_bytes() + b"\n")

        self.check_decision_reply({"decisions_read": []})
        self.check_decision_reply({"decisions_read": decision_reads(None, None, issue, source="direct")}, change=change)
        self.check_decision_reply({"decisions_read": decision_reads(None, None, issue, source="direct")}, matches=True)

    def test_the_observation_and_effects_share_the_ledger_write_lock(self) -> None:
        self.proposals_field(self.root / "proposals")
        self.sync()
        ledger = self.ledger()
        record = staff.snapshot()
        config = style_config.config_for_unit("names", record)
        row = next(row for row in unit_files.unit_worktrees(self.doc) if row.unit == "names")
        observed = style_next_adapter.live_observation(self.repo, ledger, config.route.branch_point, row.branch)
        revision = observed.ledger_revision
        self.assertIsInstance(revision, PresentLedgerRevision)
        assert isinstance(revision, PresentLedgerRevision)
        refill = style_plan.RustRefill(ledger, row, config, self.doc, self.plan, self.repo,
                                     self.plan.read_text(), frozenset(), 1)
        pending = style_ledger.publication_path(self.unit, "pending-sync")
        check_current = style_next_adapter.check_current
        decisions = style_plan._refill_decisions  # pyright: ignore[reportPrivateUsage]
        checks: list[bool] = []

        def read_paths(folder: Path, unit: str, *, reads: list[style_next_adapter.DecisionInput],
                       direct: Iterable[Path] = ()) -> None:
            self.assertEqual(unit, str(row.staff_id))
            with self.assertRaises(sqlite3.OperationalError) as locked:
                move_revision()
            self.assertEqual(locked.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
            checks.append(True)
            decisions(folder, unit, reads=reads, direct=direct)

        def check(expected: Observation, live: Observation) -> None:
            check_current(expected, live)
            with self.assertRaises(sqlite3.OperationalError) as locked:
                move_revision()
            self.assertEqual(locked.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)

        def move_revision() -> None:
            with closing(sqlite3.connect(ledger.database, timeout=0)) as writer, writer:
                _ = writer.execute("UPDATE ledger_revision SET revision = ? WHERE id=1", (revision.value ^ 1,))

        reply = {
            "status": "resume", "ticket": "1",
            "decisions_read": [],
            "observed": {"main_tip": observed.main_tip, "synced_tip": observed.synced_tip,
                         "unit_tip": observed.unit_tip, "rule_pins": dict(observed.rule_pins),
                         "ledger_revision": {"revision": revision.value}},
            "effects": [{"kind": "write_pending_sync", "target": self.tip}],
        }
        next_phase = style_plan._rust_next_phase  # pyright: ignore[reportPrivateUsage]
        with (mock.patch.object(style_next_adapter, "run_cargo_style", return_value=reply),
              mock.patch.object(berth_board, "read_board", side_effect=AssertionError("resume needs no board"))):
            with (mock.patch.object(style_next_adapter, "check_current", side_effect=check),
                  mock.patch.object(style_plan, decisions.__name__, side_effect=read_paths)):
                self.assertEqual(next_phase(refill, record, at_capacity=True), style_plan.Resumed("1"))
            self.assertEqual(len(checks), 1)
            self.assertEqual(pending.read_text(), self.tip + "\n")
            pending.unlink()
            move_revision()
            with self.assertRaisesRegex(StaleSelection, "the ledger revision changed"):
                _ = next_phase(refill, record, at_capacity=True)
            self.assertFalse(pending.exists())

    def test_the_main_head_cannot_replace_a_missing_unit_branch(self) -> None:
        self.sync()
        ledger = self.ledger()
        observe = style_next_adapter.live_observation
        self.assertIsNone(observe(self.repo, ledger, "main", "HEAD").unit_tip)
        self.assertEqual(observe(self.repo, ledger, "main", "refs/heads/main").unit_tip,
                         self.git("rev-parse", "refs/heads/main"))

    def test_the_second_board_read_sees_the_committed_wait(self) -> None:
        _ = self.rule("read")
        self.sync()
        unit = ticket_owner_id("names")
        database = self.ledger().database
        reads = 0

        def board(_repo: Path) -> berth_board.Board:
            nonlocal reads
            reads += 1
            if reads == 1:
                return self.board(*self.sources)
            with closing(sqlite3.connect(database, timeout=0)) as db:
                self.assertEqual(db.execute("SELECT unit FROM sync_waits").fetchall(), [(unit,)])
            return self.board()

        with mock.patch.object(berth_board, "read_board", side_effect=board):
            self.assertEqual(self.run_next(), (0, "phase written: 1\n", ""))
        self.assertEqual(reads, 2)
        self.assertEqual(self.sync_wait_rows(), [])

    def test_a_ticket_that_leaves_assignment_triggers_the_board_read(self) -> None:
        self.proposals_field(self.root / "proposals")
        self.sync()
        ledger = self.ledger()
        record = staff.snapshot()
        config = style_config.config_for_unit("names", record)
        row = next(row for row in unit_files.unit_worktrees(self.doc) if row.unit == "names")
        refill = style_plan.RustRefill(ledger, row, config, self.doc, self.plan, self.repo,
                                     self.plan.read_text(), frozenset(), 1)
        reads: list[style_next_adapter.SelectionBoard] = []
        holders = {"peer": frozenset({"held.rs"})}
        result: dict[str, object] = {"status": "no_work", "observed": {
            "main_tip": None, "synced_tip": None, "unit_tip": None, "rule_pins": {}, "ledger_revision": "absent",
        }}
        board = self.board()

        def select(_command: str, _repo: Path, _database: Path, _unit: str,
                   state: style_next_adapter.SelectionState) -> dict[str, object]:
            reads.append(state.board)
            if isinstance(state.board, style_next_adapter.BoardNotRead):
                self.assertEqual(state.unit_file_holders, {})
                wire = style_reader.json_object(state.value()["board"])
                return {"status": "unavailable", "prerequisite": {"kind": "board", "reason": wire["reason"]}}
            self.assertEqual(state.unit_file_holders, holders)
            return result

        next_phase = style_plan._rust_next_phase  # pyright: ignore[reportPrivateUsage]
        publish = style_plan._publish_rust_reply  # pyright: ignore[reportPrivateUsage]
        outcome = style_plan.WaitingForSync(0)
        with (mock.patch.object(style_next_adapter, "run_cargo_style", side_effect=select),
              mock.patch.object(berth_board, "read_board", return_value=board) as read,
              mock.patch.object(style_plan, "unit_file_holders", return_value=holders) as read_holders,
              mock.patch.object(style_plan, publish.__name__, return_value=outcome) as written):
            self.assertEqual(next_phase(refill, record, at_capacity=True), outcome)
        self.assertEqual(reads, [style_next_adapter.BoardNotRead(), board])
        read.assert_called_once_with(self.repo)
        read_holders.assert_called_once_with(self.repo, self.doc, ledger, str(row.staff_id))
        written.assert_called_once_with(refill, result, Observation(None, None, None, {}, NoLedgerRevision()),
                                        ProposalFiles.LIVE, repeated_refusal=None)

    def test_a_renumber_failure_keeps_the_proposal_and_ledger_in_agreement(self) -> None:
        rule = self.rule("read")
        self.proposals_field(self.root)
        self.sync()
        issue = self.held_proposal(rule, self.sources[0])
        ledger = self.ledger()
        finding, = ledger.held_findings(style_ledger.AllHeldFindings())
        record = staff.snapshot()
        config = style_config.config_for_unit("names", record)
        row = next(row for row in unit_files.unit_worktrees(self.doc) if row.unit == "names")
        observed = style_next_adapter.live_observation(self.repo, ledger, config.route.branch_point, row.branch)
        revision = observed.ledger_revision
        assert isinstance(revision, PresentLedgerRevision)
        refill = style_plan.RustRefill(ledger, row, config, self.doc, self.plan, self.repo,
                                     self.plan.read_text(), frozenset(), 1)
        pending = style_ledger.publication_path(self.unit, "pending-sync")
        reply = {
            "status": "resume", "ticket": "1",
            "decisions_read": decision_reads(self.root, self.doc, issue),
            "observed": {"main_tip": observed.main_tip, "synced_tip": observed.synced_tip,
                         "unit_tip": observed.unit_tip, "rule_pins": dict(observed.rule_pins),
                         "ledger_revision": {"revision": revision.value}},
            "effects": [
                {"kind": "waive", "finding_ids": [finding.finding_id], "reason": "resolved"},
                {"kind": "close", "issue": str(issue), "reason": "resolved"},
                {"kind": "renumber"},
                {"kind": "write_pending_sync", "target": self.tip},
            ],
        }

        def fail_renumber() -> None:
            self.assertIn(b"status: closed\n", issue.read_bytes())
            changed, = ledger.held_findings(style_ledger.AllHeldFindings())
            self.assertIsInstance(changed.state, style_ledger.Waived)
            raise style_ledger.LedgerError("renumber failed")

        next_phase = style_plan._rust_next_phase  # pyright: ignore[reportPrivateUsage]
        with (mock.patch.object(style_next_adapter, "run_cargo_style", return_value=reply),
              mock.patch.object(style_proposals, "renumber", side_effect=fail_renumber),
              self.assertRaisesRegex(style_ledger.LedgerError, "renumber failed")):
            _ = next_phase(refill, record, at_capacity=False)
        self.assertIn(b"status: closed\n", issue.read_bytes())
        committed = self.ledger()
        changed, = committed.named_held([finding.finding_id])
        self.assertIsInstance(changed.state, style_ledger.Waived)
        self.assertNotEqual(committed.selection_revision(), revision.value)
        self.assertEqual(pending.read_text(), self.tip + "\n")

    def test_selected_phase_keeps_the_unclassified_count(self) -> None:
        _ = self.rule("legacy", "")
        _ = self.rule("read")
        self.sync()
        self.assertEqual(self.run_next(), (0, "phase written: 1\n", "unclassified: 1 rules — pull nate_style\n"))

    def test_the_installed_selector_assigns_a_ticket_and_writes_its_phase(self) -> None:
        rule = self.rule("read")
        self.proposals_field(self.root / "proposals")
        self.sync()
        self.finish_judging()
        database = style_ledger.ledger_location(self.repo).database
        revision_id, initial_revision = self.ledger_revision_row(database)
        self.assertEqual(self.run_next(), (0, "phase written: 1\n", ""))
        with self.ledger() as ledger:
            ticket = ledger.ticket_get("1")
            self.assertEqual(ticket["state"], "assigned")
            self.assertEqual(ticket["rules"], [rule])
            self.assertEqual(ticket["files"], list(self.sources[:2]))
        phase, = style_plan.PHASE.finditer(self.plan.read_text())
        self.assertEqual(phase.group("id"), "1")
        row_id, revision = self.ledger_revision_row(database)
        self.assertEqual(row_id, revision_id)
        self.assertNotEqual(revision, initial_revision)


if __name__ == "__main__":
    _ = unittest.main()

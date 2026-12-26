"""Reservation availability is read from the board envelope, never inferred from failure."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from typing import cast, final
from unittest import mock

from scripts.lib.berth_board import (
    CHECK_TIMEOUT_SECONDS, Board, BoardUnavailable, MergeEmpty, MergeNotDerived, MergeProtected, MergeReleased, MergeUnavailable,
    read_board,
)


def snapshot(identity: str, status: str = "blocking", lifecycle: dict[str, object] | None = None) -> dict[str, object]:
    # The wire shapes are from cargo-berth's board/rows.rs and ledger/journal.rs.
    scopes = [{"kind": "file", "path": "Cargo.toml"}, {"kind": "tree", "path": "src/module"}]
    extent = {"status": "not_derived", "protection": scopes}
    return {
        "reservation_id": identity,
        "target": {"ref": "refs/heads/main", "short_name": "main", "source": "repository_trunk", "commit": "abc"},
        "holder": {"worktree_id": "worker", "worktree_root": "/tmp/worker", "branch": {
            "kind": "attached", "reference": "refs/heads/product-worker",
        }, "liveness": "live"},
        "source": {"kind": "explicit"}, "scopes": scopes,
        "merge_extent": extent if status == "blocking" else {"status": "released", "at_release": extent},
        "lifecycle": lifecycle or {"stage": "active" if status == "blocking" else "released"},
        "edit_blocking_status": status,
    }


def envelope(*, populated: bool = True, lifecycle: dict[str, object] | None = None) -> dict[str, object]:
    position = {"generation": 1, "journal_byte_offset": 123}
    blocking = snapshot("product-1", lifecycle=lifecycle)
    clear = snapshot("released-1", "clear")
    data: dict[str, object] = {
        "targets": [{"ref": "refs/heads/main", "commit": "abc", "reservations": ["product-1"]}] if populated else [],
        "ready_now": {"journal_position": position, "entries": [{"relation": "unordered", "reservation": blocking}] if populated else []},
        "waiting": {"journal_position": position, "entries": [{"hold": "ordering_edge", "reservation": blocking}] if populated else []},
        "unresolved_overlaps": {"journal_position": position, "entries": []},
        "unconstrained_reservations": {"journal_position": position, "entries": []},
        "resolved": {"journal_position": position, "entries": [clear] if populated else []},
    }
    return {
        "output_contract_version": 1, "verb": "board", "status": "ok", "exit_code": 0,
        "reservations": ["product-1"] if populated else [], "blocked_by": [], "message": "",
        "presentation": {}, "payload": {"kind": "board", "data": data},
    }


@final
class BerthBoardTests(unittest.TestCase):
    def read(self, value: object, *, exit_code: int = 0) -> Board | BoardUnavailable:
        completed = subprocess.CompletedProcess(["cargo-berth"], exit_code, json.dumps(value), "")
        with mock.patch("scripts.lib.berth_board.subprocess.run", return_value=completed) as run:
            result = read_board(Path("/tmp/repo"))
        run.assert_called_once_with(
            ["cargo-berth", "board", "--json"], cwd=Path("/tmp/repo"), capture_output=True, text=True, check=False,
            timeout=CHECK_TIMEOUT_SECONDS,
        )
        return result

    def test_envelope_collects_deduplicates_and_respects_scope_boundaries_and_clear_status(self) -> None:
        result = self.read(envelope())
        self.assertIsInstance(result, Board)
        if not isinstance(result, Board):
            self.fail(str(result))
        reservations = {entry.reservation_id: entry for entry in result.reservations()}
        self.assertEqual(set(reservations), {"product-1", "released-1"})
        blocking = reservations["product-1"]
        self.assertEqual((blocking.target, blocking.holder_worktree_root, blocking.holder_branch, blocking.lifecycle),
                         ("refs/heads/main", Path("/tmp/worker"), "refs/heads/product-worker", "active"))
        for path in ("Cargo.toml", "src/module", "src/module/lib.rs"):
            self.assertTrue(blocking.blocks(path), path)
            self.assertFalse(reservations["released-1"].blocks(path), path)
        for path in ("Cargo.toml/child", "src/modules/lib.rs", "src/other.rs"):
            self.assertFalse(blocking.blocks(path), path)

    def test_outstanding_reservation_carries_its_protected_tip(self) -> None:
        result = self.read(envelope(lifecycle={"stage": "outstanding", "protected_tip": "34de61b0d"}))
        if not isinstance(result, Board):
            self.fail(str(result))
        reservations = {entry.reservation_id: entry for entry in result.reservations()}
        outstanding = reservations["product-1"]
        self.assertEqual((outstanding.lifecycle, outstanding.protected_tip), ("outstanding", "34de61b0d"))
        self.assertEqual(reservations["released-1"].protected_tip, "")

    def test_last_activity_is_read_when_the_board_states_it(self) -> None:
        freshness = {"status": "fresh", "last_activity_at": "1970-01-01T00:00:01.582Z"}
        for value, expected in ((snapshot("holder"), None), ({**snapshot("holder"), "freshness": freshness}, 1_582_000_000)):
            with self.subTest(expected=expected):
                result = self.read_snapshot(value)
                if not isinstance(result, Board):
                    self.fail(str(result))
                self.assertEqual([entry.last_activity_ns for entry in result.reservations()], [expected])

    def test_a_wrong_activity_time_leaves_the_board_readable(self) -> None:
        # List 6006: one wrong time made the whole board unreadable. The last value has no zone.
        for stated in ("not a time", "2026-13-40T00:00:00Z", "2026-12-22T09:14:06"):
            with self.subTest(stated=stated):
                result = self.read_snapshot({**snapshot("holder"), "freshness": {"last_activity_at": stated}})
                if not isinstance(result, Board):
                    self.fail(str(result))
                self.assertEqual([(entry.reservation_id, entry.last_activity_ns) for entry in result.reservations()],
                                 [("holder", None)])

    def read_snapshot(self, reservation: dict[str, object]) -> Board | BoardUnavailable:
        value = envelope(populated=False)
        payload = cast(dict[str, object], value["payload"])
        data = cast(dict[str, object], payload["data"])
        data["targets"] = [{"reservations": [reservation]}]
        return self.read(value)

    def test_merge_extent_parses_live_retained_and_released_protection(self) -> None:
        working_tree: dict[str, list[str]] = {"tracked_paths": [], "untracked_paths": []}
        key = {"trunk": "a" * 40, "head": "b" * 40, "working_tree": working_tree}
        scopes = [{"kind": "file", "path": "Cargo.lock"}, {"kind": "tree", "path": "some/tree"}]
        protected = {"status": "protected", "key": key, "scopes": scopes}
        empty = {"status": "empty", "key": key}
        not_derived = {"status": "not_derived", "protection": scopes}
        parsed_scopes = ("file:Cargo.lock", "tree:some/tree")
        for extent, evidence, blocks in (
            (protected, MergeProtected(parsed_scopes), True),
            (empty, MergeEmpty(), False),
            (not_derived, MergeNotDerived(parsed_scopes), True),
        ):
            failure = "worktree unavailable"
            unavailable = {"status": "unavailable", "retained_evidence": extent, "failure": failure}
            for wire, expected, status in (
                (extent, evidence, "blocking"),
                (unavailable, MergeUnavailable(evidence, failure), "blocking"),
                ({"status": "released", "at_release": unavailable},
                 MergeReleased(MergeUnavailable(evidence, failure)), "clear"),
            ):
                with self.subTest(wire=wire):
                    result = self.read_snapshot({**snapshot("holder", status), "merge_extent": wire})
                    if not isinstance(result, Board):
                        self.fail(str(result))
                    holder, = result.reservations()
                    self.assertEqual(holder.merge_extent, expected)
                    self.assertFalse(holder.blocks_foreign("Cargo.toml"))
                    self.assertFalse(holder.blocks_foreign("Cargo.lock/child"))
                    self.assertFalse(holder.blocks_foreign("some/trees/child"))
                    self.assertEqual(holder.blocks_foreign("Cargo.lock"), blocks and status == "blocking")
                    self.assertEqual(holder.blocks_foreign("some/tree/child"), blocks and status == "blocking")

    def test_malformed_merge_extent_refuses_the_board(self) -> None:
        missing_extent = snapshot("holder")
        del missing_extent["merge_extent"]
        self.assertIsInstance(self.read_snapshot(missing_extent), BoardUnavailable)
        cases: tuple[object, ...] = (
            None, {"status": "unknown"}, {"status": "empty", "key": {}},
            {"status": "not_derived", "protection": []},
            {"status": "not_derived", "protection": ["file:Cargo.lock"]},
            {"status": "not_derived", "protection": [{"kind": "file", "path": "../Cargo.lock"}]},
            {"status": "unavailable", "failure": "worktree unavailable", "retained_evidence": {}},
            {"status": "released", "at_release": {"status": "released"}},
        )
        for extent in cases:
            with self.subTest(extent=extent):
                result = self.read_snapshot({**snapshot("holder"), "merge_extent": extent})
                self.assertIsInstance(result, BoardUnavailable)

    def test_empty_envelope_is_available_even_when_process_reports_another_status(self) -> None:
        for exit_code in (0, 1):
            with self.subTest(exit_code=exit_code):
                result = self.read(envelope(populated=False), exit_code=exit_code)
                self.assertIsInstance(result, Board)
                if isinstance(result, Board):
                    self.assertEqual(result.reservations(), ())
                    self.assertTrue(result.configured)

    def test_unconfigured_exit_four_is_an_available_empty_board(self) -> None:
        value = envelope(populated=False)
        value.update(status="unconfigured", exit_code=4, payload={"kind": "no_facts"},
                     message="this repository has no cargo-berth configuration")
        result = self.read(value, exit_code=4)
        self.assertIsInstance(result, Board)
        if isinstance(result, Board):
            self.assertEqual(result.reservations(), ())
            self.assertFalse(result.configured)

    def test_unreadable_ledger_exit_four_is_unavailable_with_its_diagnostic(self) -> None:
        value = envelope(populated=False)
        value.update(status="ledger_unreadable", exit_code=4, payload={"kind": "no_facts"},
                     message="cannot read reservation journal")
        result = self.read(value, exit_code=4)
        self.assertIsInstance(result, BoardUnavailable)
        if isinstance(result, BoardUnavailable):
            self.assertIn("cannot read reservation journal", result.reason)
            self.assertFalse(result.ledger_missing)

    def test_ledger_that_was_never_initialized_is_marked_missing(self) -> None:
        # cargo-berth board --json in a copies.py clone of hana, 2026-11-15.
        message = ("The reservation ledger could not be read: the cargo-berth ledger is not initialized; "
                   "run cargo-berth init and retry")
        value = envelope(populated=False)
        value.update(status="ledger_unreadable", exit_code=4, payload={"kind": "no_facts", "alerts": []},
                     message=message)
        result = self.read(value, exit_code=4)
        self.assertEqual(result, BoardUnavailable(message, ledger_missing=True))

    def test_empty_malformed_and_non_envelope_output_are_unavailable(self) -> None:
        for stdout, code in (("", 0), ("", 2), ("", 4), ("not json", 1), ("{}", 0), ("[]", 0), ('{"reservations": []}', 0)):
            with self.subTest(stdout=stdout, code=code):
                completed = subprocess.CompletedProcess(["cargo-berth"], code, stdout, "")
                with mock.patch("scripts.lib.berth_board.subprocess.run", return_value=completed):
                    result = read_board(Path("/tmp/repo"))
                self.assertIsInstance(result, BoardUnavailable)

    def test_missing_command_is_unavailable(self) -> None:
        with mock.patch("scripts.lib.berth_board.subprocess.run", side_effect=FileNotFoundError("cargo-berth missing")):
            result = read_board(Path("/tmp/repo"))
        self.assertIsInstance(result, BoardUnavailable)
        if isinstance(result, BoardUnavailable):
            self.assertIn("cargo-berth missing", result.reason)

    def test_a_board_that_does_not_answer_in_time_is_unavailable(self) -> None:
        # List 6219: the old call had no limit, so a busy ledger held the caller without an end.
        def expire(command: list[str], *, timeout: float = 0, **_options: object) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(command, timeout)

        with mock.patch("scripts.lib.berth_board.subprocess.run", side_effect=expire):
            result = read_board(Path("/tmp/repo"))
        self.assertIsInstance(result, BoardUnavailable)
        if isinstance(result, BoardUnavailable):
            self.assertIn(f"timed out after {CHECK_TIMEOUT_SECONDS} seconds", result.reason)

    def test_missing_or_unresolved_board_sections_do_not_look_empty(self) -> None:
        value = envelope(populated=False)
        payload = cast(dict[str, object], value["payload"])
        data = cast(dict[str, object], payload["data"])
        data["targets"] = [{"reservations": ["missing-snapshot"]}]
        self.assertIsInstance(self.read(value), BoardUnavailable)
        del data["waiting"]
        self.assertIsInstance(self.read(value), BoardUnavailable)

    def test_snapshots_in_all_sections_and_overlap_references_are_collected(self) -> None:
        value = envelope()
        payload = cast(dict[str, object], value["payload"])
        data = cast(dict[str, object], payload["data"])
        data["targets"] = [{"reservations": [snapshot("target-1")]}]
        section = cast(dict[str, object], data["unconstrained_reservations"])
        section["entries"] = [snapshot("free-1")]
        overlaps = cast(dict[str, object], data["unresolved_overlaps"])
        overlaps["entries"] = [{"deferred": "product-1", "blocker": "free-1"}]
        result = self.read(value)
        self.assertIsInstance(result, Board)
        if isinstance(result, Board):
            self.assertEqual({entry.reservation_id for entry in result.reservations()},
                             {"target-1", "product-1", "free-1", "released-1"})

    def test_unknown_status_and_incomplete_snapshot_are_unavailable(self) -> None:
        changes: tuple[dict[str, object], ...] = ({"edit_blocking_status": "unknown"}, {"scopes": []}, {"holder": {}})
        for changed in changes:
            with self.subTest(changed=changed):
                value = envelope()
                payload = cast(dict[str, object], value["payload"])
                data = cast(dict[str, object], payload["data"])
                section = cast(dict[str, object], data["ready_now"])
                section["entries"] = [{**snapshot("product-1"), **changed}]
                self.assertIsInstance(self.read(value), BoardUnavailable)

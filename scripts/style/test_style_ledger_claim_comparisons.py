"""Compare ticket claims and hand-offs on copies of the same ledger."""

import sqlite3
import subprocess
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast, final
from unittest import mock

from scripts.direct import phase_reservation, recorder_state
from scripts.lib import berth_board
from scripts.production import staff
from scripts.style import style_ledger
from scripts.style.ledger_test_support import LedgerTestCase, ticket_owner_id
from scripts.style.style_ledger import Ledger, LedgerError

CLAIM = "01900000-0000-7000-8000-000000000001"
OTHER = "01900000-0000-7000-8000-000000000002"


@final
class ClaimComparisons(LedgerTestCase):
    refusal_errors = (LedgerError, ValueError)

    def queued(self) -> Ledger:
        seed = self.ledger()
        seed.set_tip(self.initial_tip, "main")
        seed.ticket_add("1", ticket_owner_id("read"), "read", "names", "crates/alpha",
                        [self.sources[0]], [self.rule("claims")], batch_owner=style_ledger.BatchOwner("intent"))
        return seed

    def test_claim_identity(self) -> None:
        seed = self.queued()
        folder = self.root / "phases/7"

        def exercise(copy: Ledger) -> object:
            copy.ticket_assign("1", "main")
            owner = staff.StaffId(ticket_owner_id("read"))
            peer = staff.StaffId(ticket_owner_id("modules"))
            wrong = self.refusal(lambda: copy.record_berth_claim("1", CLAIM, self.repo, owner=peer))
            malformed = self.refusal(lambda: copy.record_berth_claim("1", CLAIM[:-1], self.repo))
            with mock.patch.object(copy, "git_common_directory", side_effect=[self.root, self.repo]):
                foreign = self.refusal(lambda: copy.record_berth_claim("1", CLAIM, self.repo))
            with mock.patch.object(phase_reservation, "read_phase_work_name", return_value="seven"):
                for _ in range(2):
                    copy.record_berth_claim("1", CLAIM, self.repo, phase_directory=folder, owner=owner)
                conflict = self.refusal(lambda: copy.record_berth_claim("1", CLAIM, self.repo, phase_directory=folder.parent / "8"))
            with closing(sqlite3.connect(copy.database)) as db:
                index = db.execute("SELECT sql FROM sqlite_schema WHERE name='pending_ticket_berth_claims'").fetchall()
                self.assertTrue(index)
                return wrong, malformed, foreign, conflict, index

        tables = ("berth-claims-table", "berth-claims-index")
        work = ("berth-work-table", "berth-save-work")
        actions = ("berth-worktrees-table", "berth-save-worktree", "assign") + tables + ("berth-save-claim",) + work
        self.check_recorded_tickets(seed, actions + (tables + work) * 2, exercise, proves=(
            "berth-claims-table", "berth-claims-index", "berth-work-table", "berth-save-work",
            "berth-worktrees-table", "berth-save-worktree", "decide-claim-branch", "decide-claim-owner",
            "decide-claim-id", "decide-claim-repository", "decide-claim-work"))

    def test_batch(self) -> None:
        seed = self.queued()
        owner = style_ledger.BatchOwner("intent")
        seed.ticket_add("2", ticket_owner_id("modules"), "read", "names", "crates/beta",
                        [self.sources[2]], [self.rule("queued")])

        def exercise(copy: Ledger) -> object:
            copy.ticket_drop("2", queued_only=True)
            copy.ticket_drop_batch("999", owner)
            wrong = self.refusal(lambda: copy.ticket_drop_batch("1", style_ledger.BatchOwner("other")))
            queued = self.refusal(lambda: copy.ticket_base("1"))
            premature = self.refusal(lambda: copy.ticket_merge("1"))
            copy.ticket_assign("1", "main")
            assigned = self.refusal(lambda: copy.ticket_drop("1", queued_only=True))
            base = copy.ticket_base("1")
            saved = copy.ticket_base("1")
            copy.ticket_drop_batch("1", owner)
            copy.ticket_drop("1")
            return wrong, queued, premature, assigned, base, saved, copy.ticket_get("1")

        queue = ("berth-drops-table", "berth-queue-drop")
        actions = ("drop", "berth-worktrees-table", "berth-save-worktree", "assign", "base", "reservation", "recover")
        self.check_recorded_tickets(seed, actions + queue * 2 + ("berth-finish-drop",) + queue + ("berth-finish-drop",),
                                    exercise, proves=("decide-pipeline-batch", "decide-pipeline-drop",
                                                      "decide-pipeline-base", "decide-pipeline-cleanup",
                                                      "berth-drops-table", "decide-claim-drop-queue"))

    def test_hand_off(self) -> None:
        seed = self.ledger()
        tip = self.initial_tip
        seed.set_tip(tip, "main")

        def exercise(copy: Ledger) -> object:
            unknown = self.refusal(lambda: copy.handoff_merged(tip))
            copy.handoff_add(tip)
            missing = self.refusal(lambda: copy.handoff_merged(tip))
            changes = copy.reconcile("main", "main")
            again = copy.reconcile("main", "main")
            return unknown, missing, changes, again

        self.check_recorded_tickets(seed, ("handoff",) * 4, exercise,
                                    proves=("handoff/branch_point", "decide-handoff/branch", "decide-handoff/plan/reconcile"))

    def test_merge_evidence(self) -> None:
        seed = self.ledger()
        tip = self.initial_tip
        seed.set_tip(tip, "main")
        _ = seed.reconcile("main", "main")
        seed.handoff_add(tip)

        def exercise(copy: Ledger) -> object:
            copy.handoff_merged(tip)
            copy.handoff_merged(tip)
            return copy.pending_handoffs()

        self.check_recorded_tickets(seed, ("handoff",), exercise,
                                    proves=("decide-handoff/merge", "decide-handoff/plan/first_merge"))

    def test_first_merge(self) -> None:
        seed = self.ledger()
        _ = self.git("checkout", "-q", "-b", "feature")
        self.write("README.md", "Feature")
        feature = self.commit("Add the feature")
        _ = self.git("checkout", "-q", "main")
        _ = self.git("merge", "--no-ff", "-q", "feature", "-m", "Merge the feature")
        first = self.git("rev-parse", "HEAD")
        self.write("README.md", "Later")
        tip = self.commit("Advance main")
        seed.set_tip(tip, "main")
        _ = seed.reconcile("main", "main")
        seed.handoff_add(feature)

        def exercise(copy: Ledger) -> object:
            copy.handoff_merged(feature)
            with closing(sqlite3.connect(copy.database)) as db:
                self.assertEqual(db.execute("SELECT merge_commit FROM handoffs").fetchall(), [(first,)])
            return copy.pending_handoffs()

        self.check_recorded_tickets(seed, ("handoff",), exercise,
                                    proves=("decide-handoff/merge", "decide-handoff/plan/first_merge"))

    def test_proposal(self) -> None:
        seed, _, issue, _, _ = self.checkpointed_decision_ticket()
        _ = seed.ticket_merge("1")
        seed.set_tip(self.initial_tip, "main")

        def exercise(copy: Ledger) -> object:
            unsynced = copy.unsynced_merges(issue)
            with mock.patch.object(copy, "_is_ancestor", return_value=True):
                synced = copy.unsynced_merges(issue)
            self.assertEqual(len(unsynced), 1)
            self.assertEqual(synced, ())
            return unsynced, synced, copy.unsynced_merges(issue.with_suffix(".other"))

        self.check_recorded_tickets(seed, (), exercise, read_only=True,
                                    proves=("decide-handoff/proposal", "decide-handoff/unsynced"))

    def test_pipeline(self) -> None:
        seed = self.ledger()
        rule = self.rule("pipeline")
        _ = self.git("branch", "style/main")
        seed.set_tip(self.initial_tip, "style/main")
        for ticket, path in (("10", self.sources[0]), ("2", self.sources[2])):
            seed.ticket_add(ticket, ticket_owner_id("names"), "read", "names", path.split("/src/")[0], [path], [rule])
            seed.ticket_assign(ticket, "main")
            _ = seed.ticket_base(ticket)
            self.write(path, f"pub fn work_{ticket}() {{}}\n")
            commit = self.commit(f"Checkpoint ticket {ticket}")
            self.record(rule, path, commit, ticket=ticket)
            seed.ticket_checkpoint(ticket, commit)
        _ = self.git("branch", "-f", "style/main", "main")

        def exercise(copy: Ledger) -> object:
            waiting = self.refusal(lambda: copy.ticket_merge("2"))
            changes = copy.reconcile("main", "style/main")
            self.assertEqual(changes, ("ticket 10: checkpointed -> merged", "ticket 2: checkpointed -> merged"))
            return waiting, changes, copy.ticket_merge("2"), copy.reconcile("main", "style/main")

        self.check_recorded_tickets(seed, ("handoff", "merge", "merge", "handoff"), exercise, proves=(
            "decide-pipeline-merge", "decide-pipeline-merged", "decide-merge-pending",
            "decide-handoff/plan/open", "decide-handoff/plan/candidates", "decide-handoff/plan/order"))

    def test_overlap(self) -> None:
        seed = self.queued()
        seed.ticket_assign("1", "main")
        _ = seed.ticket_base("1")
        rule = seed.ticket_get("1")["rules"][0]
        self.record(rule, self.sources[0], self.initial_tip, ticket="1")
        seed.ticket_checkpoint("1", self.initial_tip)
        seed.ticket_add("2", ticket_owner_id("read"), "read", "names", "crates/beta", [self.sources[2]], [rule])
        seed.ticket_assign("2", "main")
        _ = seed.ticket_base("2")

        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE ticket_reservations SET plan=(SELECT plan FROM ticket_reservations WHERE ticket='1') WHERE ticket='2'")

        def exercise(copy: Ledger) -> object:
            return self.refusal(lambda: copy.check_ticket_pipeline("2")), self.refusal(lambda: copy.check_ticket_pipeline("99"))

        self.check_recorded_tickets(seed, (), exercise, read_only=True, proves=("decide-pipeline-pairs",))

    def test_staff(self) -> None:
        seed = self.ledger()
        seed.ticket_add("1", ticket_owner_id("read"), "read", "names", "crates/alpha", [self.sources[0]], [self.rule("read")])
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET id='old-unit-1',unit='read'")
            _ = db.execute("UPDATE ticket_counter SET value=8")

        def exercise(copy: Ledger) -> object:
            owner = copy.bulk_holder().id
            with mock.patch.object(copy, "git_common_directory", side_effect=[self.repo, self.root]):
                missing = self.refusal(copy.bulk_holder)
            resolver = type(copy.staff_resolver())
            with (mock.patch.object(resolver, "unit_worktree", return_value=staff.PresentWorktree("remote", self.repo)),
                  mock.patch.object(resolver, "unit_config", return_value=None)):
                remote = self.refusal(copy.migrate_staff_ids)
            folder = copy.database.parent / "bulk_review"
            folder.mkdir(exist_ok=True)
            reference = folder / "old-unit-1.json"
            target = folder / "9.json"
            _ = reference.write_text('["old-unit-1", "old-unit-1-more"]')
            _ = target.write_text("conflict")
            conflict = self.refusal(lambda: copy.migrate_staff_ids(references=(reference,)))
            target.unlink()
            with mock.patch.object(copy, "_migration_owners", side_effect=[{"read": ticket_owner_id("read")}, {}]):
                changed_owner = self.refusal(lambda: copy.migrate_staff_ids(references=(reference,)))

            def change_ticket(_owners: object) -> None:
                db = cast(sqlite3.Connection, getattr(copy, "_connection"))
                _ = db.execute("UPDATE tickets SET unit='changed'")

            with mock.patch.object(copy, "_check_migration_owners", side_effect=change_ticket):
                changed_ticket = self.refusal(lambda: copy.migrate_staff_ids(references=(reference,)))
            _ = reference.write_text(target.read_text().replace('"9"', '"old-unit-1"'))
            changes = copy.migrate_staff_ids(references=(reference,))
            self.assertEqual(changes, (str(reference), str(copy.database)))
            return (owner, missing, remote, conflict, changed_owner, changed_ticket,
                    target.read_text(), copy.ticket_get("9"), copy.migrate_staff_ids())

        self.check_recorded_tickets(seed, ("migrate-staff",), exercise, proves=(
            "decide-staff-bulk", "decide-staff-owners", "decide-staff-sources", "decide-staff-kind",
            "decide-staff-current", "decide-staff-ownership", "decide-staff-location", "decide-staff-reference", "decide-staff-target"))

    def test_reconcile_release(self) -> None:
        seed = self.queued()
        seed.ticket_drop("1")
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET reservation_session_dir=?,reservation_phase='7'", (str(self.root),))
        _ = self.git("branch", "style/main")

        def exercise(copy: Ledger) -> object:
            recorder = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "released", ""))
            with mock.patch.object(style_ledger, "subprocess", SimpleNamespace(run=recorder)):
                first = copy.reconcile("main", "style/main")
                repeat = copy.reconcile("main", "style/main")
                recorder.assert_called_once_with(
                    mock.ANY, capture_output=True, text=True, check=False)
                command = cast(list[str], recorder.call_args.args[0])
                return first, repeat, command, copy.release_held_reservation("1")

        self.check_recorded_tickets(seed, ("set-tip", "handoff", "release-berth", "handoff"), exercise,
                                    proves=("decide-handoff/sync", "decide-handoff/release", "decide-claim-phase", "decide-style-branch", "release-berth"))

    def test_phase_release(self) -> None:
        seed = self.queued()
        seed.ticket_assign("1", "main")
        seed.record_berth_claim("1", CLAIM, self.repo)
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET state='merged',reservation_session_dir=?,reservation_phase='7'", (str(self.root),))

        def exercise(copy: Ledger) -> object:
            with (mock.patch.object(phase_reservation, "holds_ticket_claim", return_value=True),
                  mock.patch.object(phase_reservation, "read_phase_work_name", return_value="seven"),
                  mock.patch.object(phase_reservation, "release_claim", side_effect=OSError("busy")),
                  mock.patch.object(phase_reservation, "lifecycle", side_effect=["active", "released_after_checkpoint"]),
                  mock.patch.object(phase_reservation, "clear", return_value=True),
                  mock.patch.object(style_ledger, "subprocess", SimpleNamespace(
                      run=mock.Mock(return_value=subprocess.CompletedProcess([], 1, "", "busy")),
                      TimeoutExpired=subprocess.TimeoutExpired, SubprocessError=subprocess.SubprocessError))):
                empty = copy.release_merged_reservations("2")
                with closing(sqlite3.connect(copy.database)) as db:
                    with db:
                        _ = db.execute("UPDATE ticket_berth_claims SET worktree='relative'")
                    invalid = copy.release_merged_reservations()
                    with db:
                        _ = db.execute("UPDATE ticket_berth_claims SET worktree=?", (str(self.repo.resolve()),))
                busy = copy.release_merged_reservations()
                settled = copy.release_merged_reservations()
                self.assertIn("invalid holder worktree", str(invalid))
                self.assertIn("already released", str(settled))
                return empty, invalid, busy, settled

        self.check_recorded_tickets(seed, ("berth-release-claim", "berth-clear-phase"), exercise, proves=(
            "berth-release-claim", "berth-clear-phase", "decide-claim-merged", "decide-claim-sessions",
            "decide-claim-release-folder", "decide-claim-release-confirmed", "decide-claim-release-clear",
            "decide-claim-release-worktree", "decide-claim-release-retry"))

    def test_drop_phase(self) -> None:
        seed = self.queued()
        seed.ticket_assign("1", "main")
        folder = self.root / "phases/7"
        with mock.patch.object(phase_reservation, "read_phase_work_name", return_value="seven"):
            seed.record_berth_claim("1", CLAIM, self.repo, phase_directory=folder)
        owner = ticket_owner_id("read")

        def exercise(copy: Ledger) -> object:
            phases = [{"id": "7", "title": "1"}]
            state = {"owner_staff_id": owner, "open_phases": phases}
            recorder = mock.Mock(side_effect=[subprocess.CompletedProcess([], 1, "", "retry"),
                                              subprocess.CompletedProcess([], 0, "", "")])
            with (mock.patch.object(recorder_state, "read_state", return_value=state),
                  mock.patch.object(recorder_state, "read_open_phase_ids", side_effect=[["7"], ["8"], ["8"]]),
                  mock.patch.object(phase_reservation, "saved_ticket_claim", return_value=CLAIM),
                  mock.patch.object(style_ledger, "subprocess", SimpleNamespace(run=recorder)),
                  mock.patch.object(phase_reservation, "clear", return_value=True),
                  mock.patch.object(copy, "_release_berth_claim", side_effect=[
                      style_ledger.HeldReservationRelease("busy", True), style_ledger.HeldReservationRelease("released", False)]),
                  closing(sqlite3.connect(copy.database)) as db):
                failed = self.refusal(lambda: copy.ticket_drop("1"))
                pending = db.execute("SELECT * FROM pending_ticket_drops").fetchall()
                phases.clear()
                opened = self.refusal(lambda: copy.ticket_drop("1"))
                finished = db.execute("SELECT * FROM pending_ticket_drops").fetchall()
                self.assertEqual(pending, [("1", "", str(self.root), "7")])
                self.assertEqual(finished, [("1", "", "", "")])
                busy = self.refusal(lambda: copy.ticket_drop("1"))
                copy.ticket_drop("1")
                return failed, pending, opened, finished, busy, copy.ticket_get("1")

        queue = ("berth-drops-table", "berth-queue-drop")
        actions = ("drop",) + queue * 2 + ("berth-pending-phase",) + queue + ("berth-finish-phase",)
        actions += queue * 2 + ("berth-drop-claim", "berth-finish-drop")
        self.check_recorded_tickets(seed, actions, exercise, proves=(
            "berth-pending-phase", "berth-finish-phase", "decide-claim-drop", "decide-claim-dropped",
            "decide-claim-drop-runs", "decide-claim-drop-phases", "decide-claim-drop-id",
            "decide-claim-drop-recover", "decide-claim-drop-open", "decide-claim-drop-release"))

    def test_holder(self) -> None:
        seed, _, _, _, _ = self.checkpointed_decision_ticket()
        root = self.repo.resolve()
        journal = seed.git_common_directory(root) / phase_reservation.LEDGER_DIRECTORY / phase_reservation.JOURNAL_FILE
        journal.parent.mkdir(exist_ok=True, parents=True)
        journal.touch()
        active = berth_board.Reservation(CLAIM, "main", root, "main", (), "active", "blocking")
        board = berth_board.Board((active, replace(active, reservation_id=OTHER, lifecycle="outstanding"),
                                   replace(active, reservation_id=CLAIM[:-1] + "3", holder_worktree_root=self.root),
                                   replace(active, reservation_id=CLAIM[:-1] + "4", lifecycle="released_without_checkpoint")))

        def exercise(copy: Ledger) -> object:
            with (mock.patch.object(berth_board, "read_board", return_value=board),
                  mock.patch.object(phase_reservation, "phase_claim_holders", return_value={OTHER: root}),
                  mock.patch.object(phase_reservation, "release_claim", return_value="released"),
                  closing(sqlite3.connect(copy.database)) as db):
                merged = copy.ticket_merge("1")
                self.assertIsNotNone(cast(tuple[str] | None, db.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table' AND name='ticket_berth_releases'"
                ).fetchone()))
                saved = db.execute("SELECT * FROM ticket_berth_releases").fetchall()
                self.assertEqual(saved, [(CLAIM, "1", str(root))])
                with mock.patch.object(phase_reservation, "holder_path", return_value=self.root):
                    moved = copy.retry_merged_berth_releases()
                return merged, saved, moved, copy.release_merged_reservations(), copy.release_merged_reservations()

        actions = ("berth-worktrees-table", "berth-save-worktree", "berth-releases-table",
                   "berth-save-release", "merge", "berth-finish-release")
        self.check_recorded_tickets(seed, actions, exercise, proves=(
            "berth-releases-table", "berth-save-release", "decide-claim-holder", "decide-claim-holders",
            "decide-claim-current", "decide-claim-release-board", "decide-claim-release-group",
            "decide-claim-release-save", "decide-claim-release-path", "decide-claim-release-exclusions",
            "decide-claim-release-next"))

    def test_checkpoint_drop(self) -> None:
        seed = self.queued()
        seed.ticket_assign("1", "main")
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET reservation_session_dir=?,reservation_phase='7'", (str(self.root),))
        checkpoint = phase_reservation.PendingPhaseRelease(CLAIM, self.initial_tip, "1", self.repo)
        owner = ticket_owner_id("read")

        def exercise(copy: Ledger) -> object:
            with (mock.patch.object(phase_reservation, "saved_ticket_checkpoint", return_value=checkpoint),
                  mock.patch.object(phase_reservation, "read_phase_work_name", return_value="seven"),
                  mock.patch.object(recorder_state, "read_state", side_effect=[
                      {"owner_staff_id": "other"},
                      {"owner_staff_id": owner, "open_phases": [{"title": "1"}]},
                      {"owner_staff_id": owner}]),
                  mock.patch.object(recorder_state, "read_open_phase_ids", return_value=[]),
                  mock.patch.object(phase_reservation, "clear", return_value=True),
                  mock.patch.object(phase_reservation, "release_claim", return_value="released")):
                wrong = self.refusal(lambda: copy.ticket_drop("1"))
                missing = self.refusal(lambda: copy.ticket_drop("1"))
                copy.ticket_drop("1")
                return wrong, missing, copy.ticket_get("1")

        queue = ("berth-drops-table", "berth-queue-drop")
        tables = ("berth-claims-table", "berth-claims-index")
        work = ("berth-work-table", "berth-save-work")
        actions = ("drop",) + queue * 2 + tables + ("berth-save-claim",) + work + (queue + tables + work) * 2
        self.check_recorded_tickets(seed, actions + ("berth-drop-claim", "berth-clear-phase", "berth-finish-drop"),
                                    exercise, proves=("decide-claim-reference", "decide-claim-drop-checkpoint",
                                                      "decide-claim-drop-phases", "decide-claim-drop-id"))

    def test_deferred_merge(self) -> None:
        seed, _, _, _, _ = self.checkpointed_decision_ticket()
        journal = seed.git_common_directory(self.repo) / phase_reservation.LEDGER_DIRECTORY / phase_reservation.JOURNAL_FILE
        journal.parent.mkdir(exist_ok=True, parents=True)
        journal.touch()
        foreign = self.root / "foreign"
        foreign.mkdir()
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET reservation_session_dir=?,reservation_phase='7'", (str(self.root),))
            _ = db.execute("UPDATE ticket_berth_worktrees SET worktree=?", (str(foreign),))

        def exercise(copy: Ledger) -> object:
            with mock.patch.object(phase_reservation, "saved_ticket_claim", side_effect=ValueError("bad phase")):
                deferred = copy.ticket_merge("1")
                self.assertEqual(copy.ticket_get("1")["state"], "checkpointed")
            common = copy.git_common_directory(self.repo)

            def directory(path: Path) -> Path:
                return foreign if path == foreign else common

            with (mock.patch.object(phase_reservation, "saved_ticket_claim", return_value=""),
                  mock.patch.object(copy, "git_common_directory", side_effect=directory)):
                merged = copy.ticket_merge("1")
                self.assertIn("changed repositories", str(merged))
                return deferred, merged

        self.check_recorded_tickets(seed, ("merge",), exercise,
                                    proves=("decide-pipeline-release", "decide-claim-release-root"))

    def test_live_peer(self) -> None:
        seed = self.queued()
        seed.ticket_assign("1", "main")
        seed.ticket_add("2", ticket_owner_id("modules"), "read", "names", "crates/beta",
                        [self.sources[2]], [self.rule("peer")])
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET state='merged' WHERE id='1'")
            _ = db.execute("CREATE TABLE ticket_berth_releases (reservation TEXT PRIMARY KEY, ticket TEXT, worktree TEXT)")
            _ = db.execute("INSERT INTO ticket_berth_releases VALUES (?, '1', ?)", (CLAIM, str(self.repo.resolve())))
        _ = self.git("branch", "peer")

        def exercise(copy: Ledger) -> object:
            copy.ticket_assign("2", "peer")
            with (closing(sqlite3.connect(copy.database)) as db,
                  mock.patch.object(phase_reservation, "phase_claim_holders", return_value={}),
                  mock.patch.object(phase_reservation, "release_claim", side_effect=ValueError("busy")),
                  mock.patch.object(phase_reservation, "lifecycle", return_value="active")):
                legacy = copy.retry_merged_berth_releases()
                with db:
                    _ = db.execute("INSERT OR REPLACE INTO ticket_berth_worktrees VALUES ('2',?)", (str(self.root),))
                other = copy.retry_merged_berth_releases()
                with db:
                    _ = db.execute("UPDATE ticket_berth_worktrees SET worktree=? WHERE ticket='2'", (str(self.repo.resolve()),))
                same = copy.release_merged_reservations()
                self.assertEqual(same, ())
                return legacy, other, same

        self.check_recorded_tickets(seed, ("assign", "berth-finish-release"), exercise, proves=(
            "decide-claim-staff-tree", "decide-claim-branch", "decide-claim-live", "decide-claim-release-peer",
            "decide-claim-release-match", "decide-claim-release-next"))

    def test_the_mac_keeps_the_claim_of_a_ticket_that_moved_after_the_first_staff_read(self) -> None:
        seed = self.queued()
        seed.ticket_assign("1", "main")
        seed.ticket_add("2", ticket_owner_id("modules"), "read", "names", "crates/beta",
                        [self.sources[2]], [self.rule("peer")])
        _ = self.git("branch", "peer")
        seed.ticket_assign("2", "peer")
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET state='merged' WHERE id='1'")
            _ = db.execute("DELETE FROM ticket_berth_worktrees WHERE ticket='2'")
            _ = db.execute("CREATE TABLE ticket_berth_releases (reservation TEXT PRIMARY KEY, ticket TEXT, worktree TEXT)")
            _ = db.execute("INSERT INTO ticket_berth_releases VALUES (?, '1', ?)", (CLAIM, str(self.repo.resolve())))
        record = staff.snapshot()
        unit = ticket_owner_id("modules")

        def record_with(folder: Path) -> staff.StaffSnapshot:
            tree = staff.PresentWorktree("natedev", folder)
            return replace(record, rows=tuple(replace(row, worktree=tree) if row.id == unit else row for row in record.rows))

        with (closing(style_ledger.open_ledger(self.repo)) as ledger, mock.patch.object(staff, "is_owner", return_value=False),
              mock.patch.object(staff, "authority_snapshot", side_effect=[record_with(self.root), record_with(self.repo.resolve())]) as reads,
              mock.patch.object(phase_reservation, "phase_claim_holders", return_value={}),
              mock.patch.object(ledger, "_release_berth_claim",
                                return_value=style_ledger.HeldReservationRelease("released", False)) as release):
            _ = ledger.staff_resolver()
            self.assertEqual(ledger.release_merged_reservations(), ())
        self.assertEqual(reads.call_count, 2)
        release.assert_not_called()

    def test_phase_exclusions(self) -> None:
        seed = self.queued()
        seed.ticket_assign("1", "main")
        seed.record_berth_claim("1", CLAIM, self.repo)
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET state='dropped',reservation_session_dir='relative',reservation_phase='7'")
            _ = db.execute("CREATE TABLE ticket_berth_releases (reservation TEXT PRIMARY KEY, ticket TEXT, worktree TEXT)")
        seed.ticket_add("2", ticket_owner_id("modules"), "read", "names", "crates/beta",
                        [self.sources[2]], [self.rule("peer")])
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET state='merged' WHERE id='2'")
            _ = db.executemany("INSERT INTO ticket_berth_releases VALUES (?, '2', ?)",
                               [(claim, str(self.repo.resolve())) for claim in (CLAIM, OTHER)])
            _ = db.execute("CREATE TRIGGER move_holder AFTER DELETE ON ticket_berth_releases BEGIN "
                           + "UPDATE ticket_berth_releases SET worktree='moved'; END")

        def exercise(copy: Ledger) -> object:
            with (closing(sqlite3.connect(copy.database)) as db,
                  mock.patch.object(phase_reservation, "saved_ticket_claim", return_value=OTHER),
                  mock.patch.object(phase_reservation, "release_claim", return_value="released")):
                relative = copy.retry_merged_berth_releases()
                with db:
                    _ = db.execute("UPDATE tickets SET reservation_session_dir=? WHERE id='1'", (str(self.root),))
                with mock.patch.object(phase_reservation, "phase_claim_holders", return_value={CLAIM: self.root}):
                    conflict = copy.retry_merged_berth_releases()
                with mock.patch.object(phase_reservation, "phase_claim_holders", return_value={}):
                    with db:
                        _ = db.execute("UPDATE ticket_berth_claims SET ticket='missing'")
                    orphan = copy.retry_merged_berth_releases()
                    with db:
                        _ = db.execute("UPDATE ticket_berth_claims SET ticket='1'")
                    changed = copy.release_merged_reservations()
                    self.assertIn("saved holder changed", str(changed))
                    return relative, conflict, orphan, changed

        self.check_recorded_tickets(seed, ("berth-finish-release",), exercise, proves=(
            "decide-claim-exact", "decide-claim-exclusions", "decide-claim-release-current",
            "decide-claim-release-exact", "decide-claim-release-reference", "decide-claim-release-ticket"))

    def test_open_run(self) -> None:
        seed = self.queued()
        seed.ticket_assign("1", "main")
        owner = ticket_owner_id("read")
        record = staff.snapshot()
        active = staff.StaffSnapshot(tuple(replace(row, run=staff.OpenRun(self.root)) if row.id == owner else row
                                           for row in record.rows))
        state = {"owner_staff_id": owner, "open_phases": [{"id": "7", "title": "1"}]}

        def exercise(copy: Ledger) -> object:
            recorder = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
            with (mock.patch.object(staff, "snapshot", return_value=active),
                  mock.patch.object(recorder_state, "read_state", return_value=state),
                  mock.patch.object(recorder_state, "read_open_phase_ids", return_value=[]),
                  mock.patch.object(phase_reservation, "saved_ticket_claim", return_value=CLAIM),
                  mock.patch.object(phase_reservation, "phase_worktree", return_value=phase_reservation.KnownPhaseWorktree(self.repo)),
                  mock.patch.object(phase_reservation, "read_phase_work_name", return_value="seven"),
                  mock.patch.object(phase_reservation, "clear", return_value=True),
                  mock.patch.object(phase_reservation, "release_claim", return_value="released"),
                  mock.patch.object(style_ledger, "subprocess", SimpleNamespace(run=recorder))):
                copy.ticket_drop("1")
                recorder.assert_called_once()
                return copy.ticket_get("1")

        actions = ("drop",) + ("berth-drops-table", "berth-queue-drop") * 2
        actions += ("berth-claims-table", "berth-claims-index", "berth-save-claim", "berth-work-table",
                    "berth-save-work", "berth-pending-phase", "berth-finish-phase", "berth-drop-claim", "berth-finish-drop")
        self.check_recorded_tickets(seed, actions, exercise,
                                    proves=("decide-claim-drop-runs", "decide-claim-drop-recover"))

    def test_bulk_staff(self) -> None:
        seed = self.queued()
        with closing(sqlite3.connect(seed.database)) as db, db:
            _ = db.execute("UPDATE tickets SET id='old-bulk',unit='legacy-bulk'")
            _ = db.execute("UPDATE ticket_batch_owners SET ticket='old-bulk'")
            _ = db.execute("UPDATE ticket_counter SET value=8")

        def exercise(copy: Ledger) -> object:
            expected = next(row.id for row in staff.snapshot().find(kind="showrunner"))
            changes = copy.migrate_staff_ids()
            self.assertEqual(changes, (str(copy.database),))
            self.assertEqual(copy.ticket_get("9")["unit"], str(expected))
            self.assertEqual(copy.ticket_get("9")["unit"], str(copy.bulk_holder().id))
            return copy.ticket_get("9"), copy.migrate_staff_ids()

        self.check_recorded_tickets(seed, ("migrate-staff",), exercise,
                                    proves=("decide-staff-bulk", "decide-staff-kind", "decide-staff-location"))

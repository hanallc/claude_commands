"""Compare ticket claims and hand-offs on copies of the same ledger."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from typing import final
from unittest import mock

from scripts.direct import phase_reservation
from scripts.production import staff
from scripts.style import style_ledger
from scripts.style.ledger_test_support import LedgerTestCase, ticket_owner_id
from scripts.style.style_ledger import Ledger, LedgerError

CLAIM = "01900000-0000-7000-8000-000000000001"
OTHER = "01900000-0000-7000-8000-000000000002"


@final
class ClaimComparisons(LedgerTestCase):
    def refused(self, operation: Callable[[], object]) -> str:
        with self.assertRaises((LedgerError, ValueError)) as error:
            _ = operation()
        return str(error.exception)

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
            wrong = self.refused(lambda: copy.record_berth_claim("1", CLAIM, self.repo, owner=peer))
            malformed = self.refused(lambda: copy.record_berth_claim("1", CLAIM[:-1], self.repo))
            with mock.patch.object(copy, "git_common_directory", side_effect=[self.root, self.repo]):
                foreign = self.refused(lambda: copy.record_berth_claim("1", CLAIM, self.repo))
            with mock.patch.object(phase_reservation, "read_phase_work_name", return_value="seven"):
                for _ in range(2):
                    copy.record_berth_claim("1", CLAIM, self.repo, phase_directory=folder, owner=owner)
                conflict = self.refused(lambda: copy.record_berth_claim("1", CLAIM, self.repo, phase_directory=folder.parent / "8"))
            with closing(sqlite3.connect(copy.database)) as db:
                index = db.execute("SELECT sql FROM sqlite_schema WHERE name='pending_ticket_berth_claims'").fetchall()
                self.assertTrue(index)
                return wrong, malformed, foreign, conflict, index

        tables = ("berth-claims-table", "berth-claims-index")
        work = ("berth-work-table", "berth-save-work")
        actions = ("berth-worktrees-table", "berth-save-worktree", "assign") + tables + ("berth-save-claim",) + work
        self.compare_ticket_writers(seed, actions + (tables + work) * 2, exercise, proves=(
            "berth-claims-table", "berth-claims-index", "berth-work-table", "berth-save-work",
            "berth-worktrees-table", "berth-save-worktree", "decide-claim-branch", "decide-claim-owner",
            "decide-claim-id", "decide-claim-repository", "decide-claim-work"))

    def test_batch(self) -> None:
        seed = self.queued()
        owner = style_ledger.BatchOwner("intent")

        def exercise(copy: Ledger) -> object:
            copy.ticket_drop_batch("999", owner)
            wrong = self.refused(lambda: copy.ticket_drop_batch("1", style_ledger.BatchOwner("other")))
            queued = self.refused(lambda: copy.ticket_base("1"))
            copy.ticket_assign("1", "main")
            assigned = self.refused(lambda: copy.ticket_drop("1", queued_only=True))
            base = copy.ticket_base("1")
            saved = copy.ticket_base("1")
            copy.ticket_drop_batch("1", owner)
            copy.ticket_drop("1")
            return wrong, queued, assigned, base, saved, copy.ticket_get("1")

        queue = ("berth-drops-table", "berth-queue-drop")
        actions = ("berth-worktrees-table", "berth-save-worktree", "assign", "base", "reservation", "recover")
        self.compare_ticket_writers(seed, actions + queue * 2 + ("berth-finish-drop",) + queue + ("berth-finish-drop",),
                                    exercise, proves=("decide-pipeline-batch", "decide-pipeline-drop",
                                                      "decide-pipeline-base", "decide-pipeline-cleanup",
                                                      "berth-drops-table", "decide-claim-drop-queue"))

    def test_hand_off(self) -> None:
        seed = self.ledger()
        tip = self.initial_tip
        seed.set_tip(tip, "main")

        def exercise(copy: Ledger) -> object:
            unknown = self.refused(lambda: copy.handoff_merged(tip))
            copy.handoff_add(tip)
            missing = self.refused(lambda: copy.handoff_merged(tip))
            changes = copy.reconcile("main", "main")
            again = copy.reconcile("main", "main")
            return unknown, missing, changes, again

        self.compare_ticket_writers(seed, ("handoff",) * 4, exercise,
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

        self.compare_ticket_writers(seed, ("handoff",), exercise,
                                    proves=("decide-handoff/merge", "decide-handoff/plan/first_merge"))

    def test_proposal(self) -> None:
        seed, _, issue, _, _ = self.checkpointed_decision_ticket()
        _ = seed.ticket_merge("1")
        seed.set_tip(self.initial_tip, "main")

        def exercise(copy: Ledger) -> object:
            return copy.unsynced_merges(issue), copy.unsynced_merges(issue.with_suffix(".other"))

        self.compare_ticket_writers(seed, (), exercise, read_only=True,
                                    proves=("decide-handoff/proposal", "decide-handoff/unsynced"))

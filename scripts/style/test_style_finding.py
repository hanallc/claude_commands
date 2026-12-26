"""Check the order and scope of approval requests for the ticket reader."""

import json
import sqlite3
import unittest
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import Literal, cast
from unittest.mock import patch

from scripts.style import _rule_request, style_config, style_finding, style_ledger
from scripts.style.ledger_test_support import LedgerTestCase, PARENT, PARENT_FILE


class ApprovalRounds(unittest.TestCase):
    def check_rounds(self, paths: dict[str, tuple[str, ...]], requests: list[tuple[str, ...]],
                     change: Literal["none", "revision", "tip"] = "none",
                     scope: Literal["batch", "rows"] = "rows") -> None:
        ids = ("a", "b", "c")
        calls: list[tuple[str, ...]] = []
        decisions: list[Path] = []

        def approve(path: Path) -> bool:
            decisions.append(path)
            return True

        def read(_rules: Path, approvals: Path, pending: Sequence[str]) -> dict[str, object]:
            calls.append(tuple(pending))
            answers = cast(dict[str, dict[str, str]], json.loads(approvals.read_text()))["decisions"]
            observed = {"synced_tip": "new" if change == "tip" and len(calls) > 1 else "old",
                        "ledger_revision": {"revision": 2 if change == "revision" and len(calls) > 1 else 1}}
            rows: list[dict[str, object]] = []
            for identity in pending:
                declaration = {"status": "in_place"}
                for path in paths.get(identity, ()):
                    if path not in answers:
                        declaration = {"status": "approval_unobserved", "path": path}
                        break
                rows.append({"id": identity, "declaration": declaration})
            return {"schema": 7, "observed": observed, "findings": rows}

        def prove() -> style_finding.FindingReplies:
            return style_finding.follow_proofs(ids, (), {}, approve,
                                               follow=read, scope=scope,
                                               changed=style_ledger.ChangedBeforeLock)

        if change == "none":
            full: tuple[dict[str, object], ...] = tuple({"id": identity, "declaration": {"status": "in_place"}} for identity in ids)
            self.assertEqual(prove(), style_finding.FindingReplies("old", {"revision": 1}, full))
        else:
            with self.assertRaises(style_ledger.ChangedBeforeLock):
                _ = prove()
        self.assertEqual(calls, [ids, *requests])
        self.assertEqual(decisions, list(dict.fromkeys(Path(p) for group in paths.values() for p in group)))

    def test_one_approval(self) -> None:
        self.check_rounds({"b": ("one",)}, [("b",)])

    def test_successive_approvals(self) -> None:
        self.check_rounds({"b": ("one", "two")}, [("b",), ("b",)])

    def test_shared_approval(self) -> None:
        self.check_rounds({"a": ("one",), "c": ("one",)}, [("a", "c")])

    def test_changed_revision(self) -> None:
        self.check_rounds({"b": ("one",)}, [("b",)], "revision")

    def test_changed_tip(self) -> None:
        self.check_rounds({"b": ("one",)}, [("b",)], "tip")

    def test_batch_effects(self) -> None:
        self.check_rounds({"b": ("one",)}, [("a", "b", "c")], scope="batch")


class ProofRetries(LedgerTestCase):
    def renamed_finding(self) -> tuple[str, str]:
        ledger = self.ledger()
        identity = self.renamed_parent(ledger)
        tip = self.commit_tip(ledger, {PARENT_FILE: PARENT.replace("Parent", "Renamed")})
        return identity, tip

    def check_approval(self, identity: str, tip: str, always: bool) -> None:
        ledger = self.ledger()
        with closing(sqlite3.connect(ledger.database)) as peer:
            calls: list[Path] = []

            def approve(path: Path) -> bool:
                calls.append(path)
                if always or len(calls) == 1:
                    with peer:
                        _ = peer.execute("UPDATE ledger_revision SET revision=revision+1 WHERE id=1")
                    return True
                return False

            if always:
                attempts = 3  # The write.lock_attempts value in the configuration of LedgerTestCase.
                with self.assertRaisesRegex(style_ledger.ChangedBeforeLock, "^the ledger changed between approval rounds; rerun$"):
                    _ = ledger.declaration_reading([identity], approve)
            else:
                attempts = 2
                finding, = ledger.named_held((identity,))
                reading = ledger.declaration_reading([identity], approve)
                self.assertEqual(reading, style_ledger.DeclarationReading(tip, (style_ledger.RenameAwaitingApproval(finding),)))
            self.assertEqual(calls, [self.root / "decision.md"] * attempts)

    def test_approval_restarts_on_a_write_and_stops_at_the_attempt_limit(self) -> None:
        identity, tip = self.renamed_finding()
        for always in (False, True):
            with self.subTest(always=always), patch.object(style_config, "reader_protocol", return_value=1):
                self.check_approval(identity, tip, always)

    def test_applied_check_preserves_a_stale_revision(self) -> None:
        identity, tip = self.renamed_finding()
        with patch.object(style_config, "reader_protocol", return_value=1):
            ledger = self.ledger()
            finding, = ledger.named_held((identity,))
            stale = {"findings": [{"id": identity}], "observed": {"ledger_revision": {"revision": ledger.revision() + 1}}}
            with (patch.object(_rule_request, "read", return_value=stale),
                  self.assertRaisesRegex(style_ledger.ChangedBeforeLock, "the ledger changed while Rust read finding proofs")):
                _ = ledger.applied_check(finding, tip)

    def test_rename_and_follow_preserve_a_changed_ticket_snapshot(self) -> None:
        identity, tip = self.renamed_finding()
        with patch.object(style_config, "reader_protocol", return_value=1):
            ledger = self.ledger()
            finding, = ledger.named_held((identity,))
            read = _rule_request.read

            def changed_snapshot(operation: str, **inputs: object) -> dict[str, object]:
                if operation == "ticket_snapshot":
                    return {"status": "changed", "message": "snapshot changed"}
                return read(operation, **inputs)

            with patch.object(_rule_request, "read", changed_snapshot):
                with self.assertRaisesRegex(style_ledger.ChangedBeforeLock, "^snapshot changed$"):
                    _ = ledger.proposal_applied_check(finding, tip)
                with self.assertRaisesRegex(style_ledger.ChangedBeforeLock, "^snapshot changed$"):
                    _ = ledger.declaration_reading([identity], lambda _: True)

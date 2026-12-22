"""Check the order and scope of approval requests for both finding readers."""

import json
import os
import sqlite3
import subprocess
import unittest
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from typing import Literal, cast
from unittest.mock import patch

from scripts.lib import conf
from scripts.style import _rule_request, style_config, style_finding, style_ledger
from scripts.style.ledger_test_support import LedgerTestCase, PARENT, PARENT_FILE


class ApprovalRounds(unittest.TestCase):
    def check_rounds(self, paths: dict[str, tuple[str, ...]], requests: list[tuple[str, ...]],
                     change: Literal["none", "revision", "tip"] = "none",
                     scope: Literal["batch", "rows"] = "rows") -> None:
        ids = ("a", "b", "c")
        for reader in ("finding", "ticket"):
            with self.subTest(reader=reader):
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

                def command(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                    index = args.index("--approvals")
                    reply = read(Path(args[index-1]), Path(args[index+1]), args[index+2:])
                    return subprocess.CompletedProcess(args, 0, json.dumps(reply))

                def prove() -> style_finding.FindingReplies:
                    return style_finding.follow_proofs(Path("."), Path("ledger"), ids, (), {}, approve,
                                                       follow=read if reader == "ticket" else None, scope=scope,
                                                       changed=style_ledger.ChangedBeforeLock)

                with patch.object(subprocess, "run", command), patch("scripts.style.style_reader.reader_binary",
                                                                    return_value=Path("cargo-style")):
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


@unittest.skipUnless(os.environ.get("STYLE_TEST_FINDING_BINARY"), "requires the verified cargo-style binary")
class ProofRetries(LedgerTestCase):
    def renamed_finding(self) -> tuple[str, str]:
        ledger = self.ledger()
        identity = self.renamed_parent(ledger)
        tip = self.commit_tip(ledger, {PARENT_FILE: PARENT.replace("Parent", "Renamed")})
        return identity, tip

    def reader(self, writer: style_config.ReaderSource) -> style_ledger.Ledger:
        with (patch.object(style_config, "ticket_source", return_value=writer),
              patch.object(style_config, "finding_source", return_value=style_config.ReaderSource.RUST)):
            return self.ledger()

    def check_approval(self, writer: style_config.ReaderSource, identity: str, tip: str, always: bool) -> None:
        ledger = self.reader(writer)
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
                attempts = conf.read("style_ledger").whole("write.lock_attempts")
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
        for writer in style_config.ReaderSource:
            for always in (False, True):
                with self.subTest(writer=writer, always=always), patch.object(style_config, "reader_protocol", return_value=1):
                    self.check_approval(writer, identity, tip, always)

    def test_applied_check_preserves_a_stale_revision(self) -> None:
        identity, tip = self.renamed_finding()
        with patch.object(style_config, "reader_protocol", return_value=1):
            ledger = self.reader(style_config.ReaderSource.RUST)
            finding, = ledger.named_held((identity,))
            stale = {"findings": [{"id": identity}], "observed": {"ledger_revision": {"revision": ledger.revision() + 1}}}
            with (patch.object(_rule_request, "read", return_value=stale),
                  self.assertRaisesRegex(style_ledger.ChangedBeforeLock, "the ledger changed while Rust read finding proofs")):
                _ = ledger.applied_check(finding, tip)

    def test_rename_and_follow_preserve_a_changed_ticket_snapshot(self) -> None:
        identity, tip = self.renamed_finding()
        with patch.object(style_config, "reader_protocol", return_value=1):
            ledger = self.reader(style_config.ReaderSource.RUST)
            finding, = ledger.named_held((identity,))
            changed = {"status": "changed", "message": "snapshot changed"}
            with patch.object(_rule_request, "read", return_value=changed):
                with self.assertRaisesRegex(style_ledger.ChangedBeforeLock, "^snapshot changed$"):
                    _ = ledger.proposal_applied_check(finding, tip)
                with self.assertRaisesRegex(style_ledger.ChangedBeforeLock, "^snapshot changed$"):
                    _ = ledger.declaration_reading([identity], lambda _: True)

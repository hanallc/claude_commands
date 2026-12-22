"""Check the order and scope of approval requests for both finding readers."""

import json
import subprocess
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import Literal, cast
from unittest.mock import patch

from scripts.style import style_finding, style_ledger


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

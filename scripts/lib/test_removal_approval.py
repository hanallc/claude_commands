"""nate's approval record of one removal kind (List 2828)."""
from __future__ import annotations

from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
from typing import override
import unittest
from unittest import mock

from scripts.lib import removal_approval, removal_guard, target_leftovers
from scripts.lib.removal_approval import ApprovalPlace, RemovalKind
from scripts.lint import session_sweep, sweep

DIGEST = "a" * 64


class ApprovalRecordTests(unittest.TestCase):
    top: Path = Path()
    folder: Path = Path()
    place: ApprovalPlace = ApprovalPlace(Path(), 0, Path())

    @override
    def setUp(self) -> None:
        self.top = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="removal-approval-"))).resolve()
        os.chmod(self.top, 0o755)
        self.folder = self.top / "approvals"
        self.folder.mkdir(mode=0o755)
        self.place = ApprovalPlace(self.folder, os.getuid(), self.top)
        _ = self.enterContext(mock.patch.object(removal_approval, "approval_place", return_value=self.place))

    def write(self, kind: RemovalKind = RemovalKind.OLD_UNIT, fields: dict[str, object] | None = None) -> Path:
        record = {"kind": kind.value, "words": "yes, start old build parts", "first_run_sha256": DIGEST, **(fields or {})}
        path = self.folder / f"{kind.value}.json"
        _ = path.write_text(json.dumps(record))
        os.chmod(path, 0o644)
        return path

    def test_a_valid_record_of_the_trusted_owner_approves_only_its_kind(self) -> None:
        _ = self.write()
        self.assertEqual(removal_approval.approval_fault(RemovalKind.OLD_UNIT), "")
        self.assertIn("waits for nate's approval", removal_approval.approval_fault(RemovalKind.SESSION))

    def test_no_record_approves_nothing(self) -> None:
        for kind in RemovalKind:
            self.assertIn(f"{kind.value} ({kind.words}) waits for nate's approval", removal_approval.approval_fault(kind))

    def test_a_record_of_another_owner_approves_nothing(self) -> None:
        """The live owner is root. A record that an agent writes as the user does not count."""
        _ = self.write()
        place = ApprovalPlace(self.folder, removal_approval.ROOT_OWNER, self.top)
        with mock.patch.object(removal_approval, "approval_place", return_value=place):
            self.assertIn("does not own", removal_approval.approval_fault(RemovalKind.OLD_UNIT))

    def test_a_writable_record_or_folder_approves_nothing(self) -> None:
        path = self.write()
        os.chmod(path, 0o666)
        self.assertIn("does not own the record alone", removal_approval.approval_fault(RemovalKind.OLD_UNIT))
        os.chmod(path, 0o644)
        os.chmod(self.folder, 0o777)
        self.assertIn(f"does not own {self.folder} alone", removal_approval.approval_fault(RemovalKind.OLD_UNIT))

    def test_a_linked_record_approves_nothing(self) -> None:
        source = self.write(RemovalKind.SESSION, {"kind": RemovalKind.OLD_UNIT.value})
        (self.folder / "old-unit.json").symlink_to(source)
        self.assertIn("waits for nate's approval", removal_approval.approval_fault(RemovalKind.OLD_UNIT))

    def test_a_record_without_words_kind_or_list_digest_approves_nothing(self) -> None:
        cases: list[dict[str, object]] = [{"words": " "}, {"kind": "session"}, {"first_run_sha256": "short"}, {"words": 3}]
        for fields in cases:
            _ = self.write(fields=fields)
            self.assertIn("waits for nate's approval", removal_approval.approval_fault(RemovalKind.OLD_UNIT), fields)


class ApprovalPlaceTests(unittest.TestCase):
    def test_the_live_place_is_root_owned_and_the_sandbox_place_is_in_home(self) -> None:
        with mock.patch.object(removal_approval, "initial_user_namespace", return_value=True):
            self.assertEqual(removal_approval.approval_place(),
                             ApprovalPlace(removal_approval.APPROVAL_DIRECTORY, removal_approval.ROOT_OWNER, Path("/")))
        with mock.patch.object(removal_approval, "initial_user_namespace", return_value=False):
            home = Path.home()
            self.assertEqual(removal_approval.approval_place(),
                             ApprovalPlace(home / removal_approval.SANDBOX_APPROVALS, os.getuid(), home))


def row(path: str, reason: str, size: int) -> str:
    return removal_guard.ListedEntry(removal_guard.Tool.BUILD, Path(path), Path(path).parent, size,
                                     removal_guard.UnknownMaker.NO_EVIDENCE, reason, "", 1).line()


class FirstRunTests(unittest.TestCase):
    lists: Path = Path()

    @override
    def setUp(self) -> None:
        home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="first-run-")))
        _ = self.enterContext(mock.patch.object(Path, "home", return_value=home))
        self.lists = home / removal_guard.LIST_DIRECTORY
        self.lists.mkdir(parents=True)

    def first_run(self, kind: str) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = sweep.first_run_main([kind])
        return code, out.getvalue()

    def test_the_list_holds_only_the_rows_of_its_kind_with_size_total_and_digest(self) -> None:
        old = [row("/build/a/target/debug/deps/x-1", target_leftovers.Kind.OLD_UNIT.value, 2**30),
               row("/build/a/target/debug/deps/y-2", target_leftovers.Kind.OLD_UNIT.value, 0)]
        other = row("/session/s1", session_sweep.ENDED_REASON, 5)
        _ = (self.lists / "sweep-1a.jsonl").write_text("\n".join([old[0], other, old[1]]) + "\n")
        code, out = self.first_run("old-unit")
        self.assertEqual(code, 0)
        self.assertIn("/build/a/target/debug/deps/x-1\t1.00 GiB\t", out)
        self.assertIn("/build/a/target/debug/deps/y-2\tnot measured\t", out)
        self.assertNotIn("/session/s1", out)
        self.assertIn("total: 2 rows, 1.00 GiB measured", out)
        digest = hashlib.sha256("".join(f"{line}\n" for line in old).encode()).hexdigest()
        self.assertIn(f"first_run_sha256: {digest}", out)

    def test_the_newest_list_is_read(self) -> None:
        older, newer = self.lists / "sweep-1.jsonl", self.lists / "sweep-2.jsonl"
        _ = older.write_text(row("/session/old", session_sweep.ENDED_REASON, 1) + "\n")
        _ = newer.write_text(row("/session/new", session_sweep.ENDED_REASON, 1) + "\n")
        os.utime(older, ns=(1, 1))
        _, out = self.first_run("session")
        self.assertIn("/session/new", out)
        self.assertNotIn("/session/old", out)

    def test_no_list_and_the_outside_kind_print_no_rows(self) -> None:
        self.assertEqual(self.first_run("session")[0], 1)
        self.assertEqual(self.first_run("outside")[0], 1)

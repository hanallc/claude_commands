"""nate's approval record of one removal kind (List 2828)."""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import pwd
import sys
import tempfile
from typing import cast, override
import unittest
from unittest import mock

from scripts.lib import finished_output, removal_approval, removal_guard, target_leftovers
from scripts.lib.removal_approval import ApprovalPlace, RemovalKind
from scripts.lint import aws_package_sweep, base_sweep, picture_sweep, session_sweep, sweep, tmp_sweep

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
        # The check also looks for a yes record and a stop file under HOME.
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.top)})))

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


def row(path: str, reason: str, size: int, tool: removal_guard.Tool = removal_guard.Tool.BUILD) -> str:
    return removal_guard.ListedEntry(tool, Path(path), Path(path).parent, size,
                                     removal_guard.UnknownMaker.NO_EVIDENCE, reason, "", 1).line()


def write_full_report(path: Path, rows: Sequence[str]) -> None:
    _ = path.write_text("\n".join(rows) + "\n")
    _ = path.with_name(sweep.FULL_SWEEP_REPORT).write_text(f"{path.name}\n")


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
        write_full_report(self.lists / "sweep-1a.jsonl", [old[0], other, old[1]])
        code, out = self.first_run("old-unit")
        self.assertEqual(code, 0)
        self.assertIn("/build/a/target/debug/deps/x-1\t1.00 GiB\t", out)
        self.assertIn("/build/a/target/debug/deps/y-2\t0.00 GiB\t", out)
        self.assertNotIn("/session/s1", out)
        self.assertIn("total: 2 rows, 1.00 GiB\n", out)
        digest = hashlib.sha256("".join(f"{line}\n" for line in old).encode()).hexdigest()
        self.assertIn(f"first_run_sha256: {digest}", out)
        retired = row("/build/proof/gone/work", finished_output.RETIRED_BUILD_REASON, 1)
        write_full_report(self.lists / "sweep-2a.jsonl", [retired])
        for platform, kind in (("linux", RemovalKind.RETIRED_UNIT_BUILD), ("darwin", RemovalKind.MAC)):
            with self.subTest(platform=platform), mock.patch.object(sys, "platform", platform):
                code, out = self.first_run(kind.value)
                self.assertEqual(code, 0, out)
                self.assertIn("/build/proof/gone/work\t", out)

    def test_the_list_line_tells_a_measured_size_from_a_row_that_was_not_measured(self) -> None:
        """A size of 0 is a measured size for an empty scratch folder. For a retired build, nothing measured the row."""
        scratch, retired = tmp_sweep.ENDED_SCRATCH_REASON, finished_output.RETIRED_BUILD_REASON
        berth, stage = finished_output.FINISHED_BERTH_REASON, sweep.BERTH_STAGE_REASON
        cases: tuple[tuple[RemovalKind, tuple[tuple[str, int], ...], str], ...] = (
            (RemovalKind.SCRATCH, ((scratch, 0), (scratch, 0)), "2 rows, 0.00 GiB"),
            (RemovalKind.SCRATCH, ((scratch, 0), (scratch, 2**30)), "2 rows, 1.00 GiB"),
            (RemovalKind.RETIRED_UNIT_BUILD, ((retired, 0), (retired, 0)), "2 rows, size not measured"),
            (RemovalKind.RETIRED_UNIT_BUILD, ((retired, 2**30), (retired, 0), (retired, 2**31)),
             "3 rows, 3.00 GiB, 1 rows not measured"),
            (RemovalKind.RETIRED_UNIT_BUILD, ((retired, 2**30), (retired, 2**31)), "2 rows, 3.00 GiB"),
            (RemovalKind.CARGO_BERTH_OUTPUT, ((berth, 2**30), (stage, 0)), "2 rows, 1.00 GiB, 1 rows not measured"),
        )
        for kind, sizes, total in cases:
            with self.subTest(kind=kind, sizes=sizes), mock.patch.object(sys, "platform", "linux"):
                tool = removal_guard.Tool.TEMPORARY if kind is RemovalKind.SCRATCH else removal_guard.Tool.BUILD
                lines = [row(f"/build/p/u/{index}", reason, size, tool) for index, (reason, size) in enumerate(sizes)]
                write_full_report(self.lists / f"{tool.value}-1a.jsonl", lines)
                code, out = self.first_run(kind.value)
                self.assertEqual(code, 0, out)
                mark = hashlib.sha256("".join(f"{line}\n" for line in lines).encode()).hexdigest()[:12]
                self.assertIn(f"\ntotal: {total}\n", out)
                self.assertEqual(out.splitlines()[-1], f"{kind.words}: {total} ({kind.value} {mark})")
                self.assertEqual(out.count("\tnot measured\t"),
                                 0 if kind is RemovalKind.SCRATCH else sum(size == 0 for _, size in sizes))

    @unittest.skipUnless(sys.platform == "linux", "the first-run list of this kind is on natedev")
    def test_first_run_measures_each_idle_copy(self) -> None:
        kept, gone = self.lists.parent / "build/unit/1", self.lists.parent / "build/unit/2"
        (kept / "target").mkdir(parents=True)
        _ = (kept / "target/data").write_bytes(os.urandom(11 * 2**20))
        write_full_report(self.lists / "sweep-1a.jsonl", [
            row(str(kept), "expired build folder", 0), row(str(gone), "saved numbered copy removal", 0)])
        code, out = self.first_run("idle-copy")
        self.assertEqual(code, 0, out)
        self.assertIn(f"{kept}\t0.01 GiB\texpired build folder\n", out)
        self.assertIn(f"{gone}\tnot measured\tsaved numbered copy removal\n", out)
        self.assertIn("\ntotal: 2 rows, 0.01 GiB, 1 rows not measured\n", out)

    def test_the_newest_full_list_is_read(self) -> None:
        older, newer = self.lists / "sweep-1.jsonl", self.lists / "sweep-2.jsonl"
        write_full_report(older, [row("/session/old", session_sweep.ENDED_REASON, 1)])
        status, out = self.first_run("session")
        self.assertEqual(status, 0)
        self.assertIn("/session/old", out)
        write_full_report(newer, [row("/session/new", session_sweep.ENDED_REASON, 1)])
        status, out = self.first_run("session")
        self.assertEqual(status, 0)
        self.assertIn("/session/new", out)
        self.assertNotIn("/session/old", out)

    def test_no_list_and_the_outside_kind_print_no_rows(self) -> None:
        self.assertEqual(self.first_run("session")[0], 1)
        self.assertEqual(self.first_run("outside")[0], 1)

    def test_first_run_lists_only_ended_scratch_and_requires_its_proof(self) -> None:
        def tmp_row(tool: removal_guard.Tool, path: str, reason: str = "idle entry") -> str:
            return removal_guard.ListedEntry(tool, Path(path), Path(path).parent, 1,
                                             removal_guard.UnknownMaker.NO_EVIDENCE, reason, "", 1).line()

        folder = "/tmp/claude/session/66666666-7777-8888-9999-000000000000"
        scratch_row = tmp_row(removal_guard.Tool.TEMPORARY, folder, tmp_sweep.ENDED_SCRATCH_REASON)
        idle_row = tmp_row(removal_guard.Tool.TEMPORARY, "/tmp/claude/shots")
        code_row = tmp_row(removal_guard.Tool.DATACLASS, "/var/tmp/dataclass-code-1000/cpython-313/a.py")
        _ = (self.lists / "tmp_sweep-1a.jsonl").write_text(f"{scratch_row}\n{idle_row}\n{code_row}\n")
        _ = (self.lists / "sweep-1a.jsonl").write_text(row("/session/s1", session_sweep.ENDED_REASON, 5) + "\n")
        code, out = self.first_run("scratch")
        self.assertEqual(code, 0)
        self.assertIn(f"{folder}\t", out)
        self.assertNotIn("/tmp/claude/shots", out)
        self.assertNotIn("dataclass-code-1000", out)
        code, out = self.first_run("dataclass-code")
        self.assertEqual(code, 0)
        self.assertIn("dataclass-code-1000/cpython-313/a.py\t", out)
        self.assertNotIn("/session/s1", out)
        self.assertEqual(sweep.proof_state(RemovalKind.DATACLASS_CODE),
                         ("none: no removal exists for this kind yet", False))
        with mock.patch.dict(os.environ, {"LINT_SWEEP_STATE_DIR": str(self.lists.parent)}):
            self.assertEqual(sweep.proof_state(RemovalKind.SCRATCH),
                             (str(self.lists.parent / "scratch-removal-proof.json"), False))

    def test_a_row_of_an_unknown_reason_has_no_kind(self) -> None:
        line = row("/build/a/target/debug/x", "a new class of row", 1)
        self.assertIsNone(sweep.row_kind(removal_guard.ListedEntry.parse(line)))
        for reason, kind in ((finished_output.FINISHED_REASON, RemovalKind.BUILD_OUTPUT),
                             (finished_output.IDLE_WORKTREE_OUTPUT_REASON, RemovalKind.IDLE_WORKTREE_OUTPUT),
                             (finished_output.FINISHED_BERTH_REASON, RemovalKind.CARGO_BERTH_OUTPUT),
                             (finished_output.IDLE_BERTH_REASON, RemovalKind.CARGO_BERTH_OUTPUT),
                             (base_sweep.REASON, RemovalKind.LEFT_LIST_BASE),
                             (aws_package_sweep.REASON, RemovalKind.AWS_TEST_PACKAGE),
                             (picture_sweep.REASON, RemovalKind.UNUSED_PICTURE),
                             (sweep.BERTH_STAGE_REASON, RemovalKind.CARGO_BERTH_OUTPUT),
                             (sweep.FINISHED_WORKTREE_REASON, RemovalKind.FINISHED_WORKTREE),
                             (sweep.FINISHED_WORKTREE_EQUAL_REASON, RemovalKind.FINISHED_WORKTREE_EQUAL)):
            with self.subTest(reason=reason), mock.patch.object(sys, "platform", "linux"):
                self.assertIs(sweep.row_kind(removal_guard.ListedEntry.parse(row("/build/a/target", reason, 1))), kind)
        # nate approved build-output for its reasons only.
        self.assertNotIn(finished_output.IDLE_WORKTREE_OUTPUT_REASON, sweep.BUILD_OUTPUT_REASONS)


class ApproveTests(unittest.TestCase):
    home: Path = Path()
    place: ApprovalPlace = ApprovalPlace(Path(), 0, Path())
    old_unit_row: str = ""

    @override
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="approve-"))).resolve()
        os.chmod(self.home, 0o755)
        self.place = ApprovalPlace(self.home / "approvals", os.getuid(), self.home)
        lists = self.home / removal_guard.LIST_DIRECTORY
        lists.mkdir(parents=True)
        self.old_unit_row = row("/build/a/target/debug/deps/x-1", target_leftovers.Kind.OLD_UNIT.value, 2**30)
        write_full_report(lists / "sweep-1.jsonl", [self.old_unit_row])
        write_full_report(lists / "sweep-2.jsonl", [self.old_unit_row])
        write_full_report(lists / "sweep-3.jsonl", [
            self.old_unit_row,
            row("/build/a/target", finished_output.FINISHED_REASON, 2**30),
            row("/session/s", session_sweep.ENDED_REASON, 1),
        ])
        account = mock.Mock(spec=pwd.struct_passwd)
        account.pw_dir = str(self.home)
        _ = self.enterContext(mock.patch.object(removal_approval, "approval_place", return_value=self.place))
        _ = self.enterContext(mock.patch.object(pwd, "getpwnam", return_value=account))
        _ = self.enterContext(mock.patch.object(os, "geteuid", return_value=0))
        _ = self.enterContext(mock.patch.object(sys.stdin, "isatty", return_value=True))
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "SUDO_USER": "nate", "HOME": str(self.home), "LINT_SWEEP_STATE_DIR": str(self.home / "sweep-state"),
        })))
        proof = target_leftovers.OLD_UNIT_RULE.path()
        proof.parent.mkdir()
        _ = proof.write_text(json.dumps({"removal_lists": ["sweep-1.jsonl", "sweep-2.jsonl", "sweep-3.jsonl"]}))

    def approve(self, kind: str, *answers: str) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch("builtins.input", side_effect=list(answers)), redirect_stdout(out):
            code = sweep.approve_main([kind])
        return code, out.getvalue()

    def test_yes_and_words_write_a_record_that_names_the_first_run_digest(self) -> None:
        code, out = self.approve("old-unit", "yes", "Start removal of old build parts.")
        self.assertEqual(code, 0, out)
        self.assertIn("total: 1 rows, 1.00 GiB\n", out)
        record = cast(dict[str, object], json.loads((self.place.folder / "old-unit.json").read_text()))
        digest = hashlib.sha256(f"{self.old_unit_row}\n".encode()).hexdigest()
        self.assertEqual(record, record | {"kind": "old-unit", "words": "Start removal of old build parts.",
                                           "first_run_sha256": digest})
        self.assertEqual(removal_approval.approval_fault(RemovalKind.OLD_UNIT), "")
        self.assertNotEqual(removal_approval.approval_fault(RemovalKind.SESSION), "")

    def test_any_answer_but_yes_or_no_words_approves_nothing(self) -> None:
        self.assertEqual(self.approve("old-unit", "y")[0], 1)
        self.assertEqual(self.approve("old-unit", "yes", " ")[0], 1)
        self.assertFalse(self.place.folder.exists())

    def test_a_kind_without_its_proof_record_cannot_be_approved(self) -> None:
        self.assertEqual(self.approve("session")[0], 1)
        self.assertFalse(self.place.folder.exists())

    def test_build_output_without_a_proof_record_cannot_be_approved(self) -> None:
        for kind in ("build-output", "idle-worktree-output", "cargo-berth-output", "idle-copy"):
            with self.subTest(kind=kind):
                status, out = self.approve(kind)
                self.assertEqual(status, 1)
                self.assertIn(f"/{kind}-removal-proof.json (missing)", out)
                self.assertFalse(self.place.folder.exists())

    def test_without_sudo_nothing_is_asked_or_written(self) -> None:
        with mock.patch.object(os, "geteuid", return_value=1000):
            self.assertEqual(self.approve("old-unit")[0], 1)
        self.assertFalse(self.place.folder.exists())

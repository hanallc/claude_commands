"""Test the checks of the outside sweep. test_outside_sweep_bwrap.py proves the list."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import override
import unittest
from unittest import mock

from scripts.lib import folder_publication, removal_guard
from scripts.lint import outside_sweep, tmp_sweep
from scripts.production import staff

GROUP = {"name": "a", "what": "b", "not_in_it": "c", "paths": ["/tmp/x"]}
REVIEW = {"reviewed_at": "2026-12-26T01:27:00+07:00", "groups": [GROUP]}


@unittest.skipUnless(sys.platform == "linux", "the outside sweep runs on natedev")
class OutsideSweepTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="outside-sweep-"))).resolve()

    def write(self, review: object) -> Path:
        path = self.root / "review.json"
        _ = path.write_text(json.dumps(review))
        return path

    def run_list(self, review: object) -> tuple[int, str]:
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(output):
            status = outside_sweep.main(["list", "--review", str(self.write(review))])
        return status, output.getvalue()

    def test_a_review_with_a_wrong_form_gives_no_list(self) -> None:
        reviews: dict[str, object] = {
            "no groups": {"reviewed_at": REVIEW["reviewed_at"]},
            "no zone": REVIEW | {"reviewed_at": "2026-12-26T01:27:00"},
            "a time after now": REVIEW | {"reviewed_at": "2099-01-01T00:00:00+07:00"},
            "no text of what is not in it": REVIEW | {"groups": [{key: GROUP[key] for key in ("name", "what", "paths")}]},
            "a path that is not text": REVIEW | {"groups": [GROUP | {"paths": [1]}]},
            "a path two times": REVIEW | {"groups": [GROUP, GROUP]},
            "not an object": "a review",
        }
        for name, review in reviews.items():
            with self.subTest(name), mock.patch.object(outside_sweep, "judge_review",
                                                       side_effect=AssertionError("it checked a wrong review")):
                status, printed = self.run_list(review)
                self.assertEqual(status, 1, printed)
                self.assertTrue(printed.startswith("outside sweep: "), printed)

    def test_an_incomplete_process_scan_gives_no_list(self) -> None:
        scans = {"it did not end": (tmp_sweep.ProcessUsesIncomplete(), tmp_sweep.PROCESS_SCAN_INCOMPLETE),
                 "it could not read one process": (
                     tmp_sweep.ProcessUsesKnown([], unreadable_process_pids=(7,), incomplete_reasons={7: "pid 7: fault"}),
                     f"{tmp_sweep.PROCESS_SCAN_INCOMPLETE}: pid 7: fault")}
        for name, (scan, reason) in scans.items():
            with (self.subTest(name), mock.patch.object(outside_sweep, "protected_folders", return_value={}),
                  mock.patch.object(tmp_sweep, "process_uses_with_lsof", return_value=scan),
                  mock.patch.object(removal_guard.RemovalList, "publish", side_effect=AssertionError("it wrote a list"))):
                status, printed = self.run_list(REVIEW)
                self.assertEqual((status, printed), (1, f"outside sweep: {reason}\n"))

    def test_a_review_with_no_path_that_goes_gives_no_list(self) -> None:
        with (mock.patch.object(outside_sweep, "protected_folders", return_value={}),
              mock.patch.object(tmp_sweep, "process_uses_with_lsof", return_value=tmp_sweep.ProcessUsesKnown([])),
              mock.patch.object(removal_guard.RemovalList, "publish", side_effect=AssertionError("it wrote a list"))):
            status, printed = self.run_list(REVIEW | {"groups": [GROUP | {"paths": [str(self.root / "missing")]}]})
        self.assertEqual((status, printed.splitlines()[-1]), (0, "no path passed the checks, so there is no removal list"))

    def reason(self, path: Path, reviewed_ns: int, reviewed: tuple[Path, ...] = ()) -> str:
        """Why the path stays, or an empty text when it goes."""
        found = outside_sweep.judge(path, reviewed_ns, {}, {outside_sweep.file_id(other): other for other in reviewed})
        return found.reason if isinstance(found, outside_sweep.Staying) else ""

    def folder(self, name: str) -> Path:
        folder = self.root / name
        folder.mkdir(parents=True)
        _ = (folder / "file").write_text(name)
        return folder

    def test_each_check_of_a_path_keeps_it(self) -> None:
        folder = self.folder("folder")
        repository = self.folder("clean")
        bare = self.root / "bare.git"
        for command in (["init", "-q", str(repository)], ["init", "-q", "--bare", str(bare)]):
            _ = subprocess.run(["git", *command], check=True, capture_output=True, timeout=10)
        pipe = self.root / "pipe"
        os.mkfifo(pipe)
        other = self.root / "other-name"
        os.link(folder / "file", other)
        closed = self.folder("closed")
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o700)
        cases = {
            folder: "", folder / "file": "",
            Path(f"{folder}/../folder"): "the path is not absolute and plain",
            Path("folder"): "the path is not absolute and plain",
            pipe: "it is not a folder or a regular file",
            other: f"it is the same file as {folder / 'file'}, which is in the review",
            repository: "it holds a Git repository",
            repository / "file": "it is in a Git repository",
            repository / ".git/objects": "it is in a Git repository",
            bare: "it holds a bare Git repository",
            bare / "objects": "it is in a Git repository",
        }
        objects = self.folder("store")
        for name in outside_sweep.OBJECT_FOLDERS:
            (objects / name).mkdir()
        cases |= {objects: "it holds Git objects", objects / "pack": "it is in a Git repository"}
        now = time.time_ns()
        for path, reason in cases.items():
            with self.subTest(str(path)):
                self.assertEqual(self.reason(path, now, (folder / "file",)), reason)
        self.assertTrue(self.reason(closed, now).startswith(f"{tmp_sweep.UNREADABLE}: "))
        with mock.patch.object(os, "getuid", return_value=os.getuid() + 1):
            self.assertEqual(self.reason(folder, now), "another user owns an entry in it")

    def test_a_change_with_an_old_time_keeps_the_path(self) -> None:
        old = 1_790_000_000
        copied, moved = self.folder("copied"), self.folder("moved")
        kept = self.folder("kept")
        now = time.time_ns()
        # The kernel clock for file times can be some milliseconds behind.
        time.sleep(0.05)
        source = self.root / "source"
        _ = source.write_text("new work")
        os.utime(source, (old, old))
        _ = shutil.copy2(source, copied / "file")
        os.utime(copied, (old, old))
        _ = moved.rename(self.root / "moved-here")
        self.assertEqual({name: self.reason(self.root / name, now) for name in ("copied", "moved-here", kept.name)},
                         {"copied": "it changed after the review", "moved-here": "it changed after the review", "kept": ""})

    def test_only_the_saved_results_of_cloud_tests_go_from_a_repository(self) -> None:
        state = ".claude/.git/worktrees/12"
        result, log = self.folder(f"{state}/cloud-gates/gate-1"), self.folder(f"{state}/logs")
        with mock.patch.object(Path, "home", return_value=self.root):
            self.assertEqual([self.reason(path, time.time_ns()) for path in (result, log)], ["", "it is in a Git repository"])

    def test_a_mount_and_a_running_session_keep_each_folder_above_them(self) -> None:
        mounted, session, free = self.folder("around/mounted"), self.folder("sessions/one"), self.folder("free")
        home, temporary = self.folder("home"), self.folder("temporary")
        own = (home, self.folder("home/.claude"), self.folder(f"home/{removal_guard.LIST_DIRECTORY}"), temporary)
        with (mock.patch.object(Path, "home", return_value=home),
              mock.patch.object(outside_sweep, "TEMPORARY_ROOTS", (temporary,)),
              mock.patch.object(folder_publication, "linux_mount_points", return_value=(mounted / "file",)),
              mock.patch.object(outside_sweep, "running_session_folders", return_value=(session,)),
              mock.patch.object(staff, "snapshot", return_value=SimpleNamespace(rows=()))):
            protected = outside_sweep.protected_folders()
        self.assertEqual([protected.get(outside_sweep.file_id(path))
                          for path in (mounted / "file", mounted.parent, session, session.parent, free)],
                         [outside_sweep.MUST_STAY] * 4 + [None])
        for path in own:
            self.assertEqual(protected.get(outside_sweep.file_id(path)), outside_sweep.MUST_STAY, path)

    def test_unknown_running_sessions_give_no_list(self) -> None:
        with (mock.patch.object(staff, "snapshot", return_value=SimpleNamespace(rows=())),
              mock.patch.object(tmp_sweep, "running_session_ids", return_value=None),
              mock.patch.object(removal_guard.RemovalList, "publish", side_effect=AssertionError("it wrote a list"))):
            status, printed = self.run_list(REVIEW)
        self.assertEqual((status, printed), (1, "outside sweep: the running sessions cannot be read\n"))

    def test_a_used_file_names_each_folder_above_it_by_its_identity(self) -> None:
        """A process can use a folder with another name, as /session and the session folder in the home are one folder."""
        used, free = self.folder("folder/part"), self.folder("free")
        named = self.folder(f"named{tmp_sweep.DELETED_SUFFIX}")
        uses = outside_sweep.reasons_by_file([(used, "works in it"), (free / "gone", "has a file open in it"),
                                              (named, "works in it")])
        self.assertEqual([uses.get(outside_sweep.file_id(path)) for path in (used, used.parent, free, free / "file", named)],
                         ["works in it", "works in it", "has a file open in it", None, "works in it"])

    def test_an_open_socket_keeps_the_path_with_each_name(self) -> None:
        """The list of sockets names an open socket as its program did, which can be a name of another folder."""
        for name, kind in (("stream", socket.SOCK_STREAM), ("datagram", socket.SOCK_DGRAM)):
            folder = self.folder(f"{name}\nfolder")
            descriptor = os.open(folder, os.O_RDONLY)
            self.addCleanup(os.close, descriptor)
            with self.subTest(name), socket.socket(socket.AF_UNIX, kind) as program:
                program.bind(f"/proc/self/fd/{descriptor}/socket")
                if kind == socket.SOCK_STREAM:
                    program.listen()
                self.assertEqual(self.reason(folder, time.time_ns()), outside_sweep.OPEN_SOCKET)
            self.assertEqual(self.reason(folder, time.time_ns()), "")


if __name__ == "__main__":
    _ = unittest.main()

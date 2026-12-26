"""Test the checks of the outside sweep. test_outside_sweep_bwrap.py proves the list and the removal."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager, redirect_stderr, redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import override
import unittest
from unittest import mock

from scripts.lib import build_folder_lock, folder_publication, removal_guard, session_folder
from scripts.lint import outside_sweep, tmp_sweep
from scripts.production import staff

GROUP = {"name": "a", "what": "b", "not_in_it": "c", "paths": ["/tmp/x"]}
REVIEW = {"unchanged_since": "2026-12-26T01:27:00+07:00", "groups": [GROUP]}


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
            "no groups": {"unchanged_since": REVIEW["unchanged_since"]},
            "no zone": REVIEW | {"unchanged_since": "2026-12-26T01:27:00"},
            "a time after now": REVIEW | {"unchanged_since": "2099-01-01T00:00:00+07:00"},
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
            with (self.subTest(name), mock.patch.object(outside_sweep, "protected_places", return_value=outside_sweep.Protected()),
                  mock.patch.object(tmp_sweep, "process_uses_with_lsof", return_value=scan),
                  mock.patch.object(removal_guard.RemovalList, "publish", side_effect=AssertionError("it wrote a list"))):
                status, printed = self.run_list(REVIEW)
                self.assertEqual((status, printed), (1, f"outside sweep: {reason}\n"))

    def test_a_review_with_no_path_that_goes_gives_no_list(self) -> None:
        with (mock.patch.object(outside_sweep, "protected_places", return_value=outside_sweep.Protected()),
              mock.patch.object(tmp_sweep, "process_uses_with_lsof", return_value=tmp_sweep.ProcessUsesKnown([])),
              mock.patch.object(removal_guard.RemovalList, "publish", side_effect=AssertionError("it wrote a list"))):
            status, printed = self.run_list(REVIEW | {"groups": [GROUP | {"paths": [str(self.root / "missing")]}]})
        self.assertEqual((status, printed.splitlines()[-1]), (0, "no path passed the checks, so there is no removal list"))

    def reason(self, path: Path, newest_ns: int, reviewed: tuple[Path, ...] = ()) -> str:
        """Why the path stays, or an empty text when it goes."""
        found = outside_sweep.judge(path, newest_ns, outside_sweep.Protected(), {outside_sweep.file_id(other): other for other in reviewed})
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
        for path in (closed, closed / "file"):
            self.assertTrue(self.reason(path, now).startswith(f"{tmp_sweep.UNREADABLE}: "))
        with mock.patch.object(os, "getuid", return_value=os.getuid() + 1):
            self.assertEqual(self.reason(folder, now), "another user owns an entry in it")
        with mock.patch.object(Path, "home", return_value=self.root):
            self.assertEqual([self.reason(path, now) for path in (folder, folder / "file")], [outside_sweep.IN_HOME, ""])

    def test_a_link_into_the_nix_store_keeps_the_path(self) -> None:
        """Nix keeps a built system as long as such a link is there."""
        system, other = self.folder("system"), self.folder("other")
        (system / "below").mkdir()
        link = system / "below/result"
        for target in ("/nix/store/0k0vvgpyc67d-nixos-system", "//nix/store", "/nix/var/nix/profiles/system", f"{'../' * 40}nix/store/x"):
            with self.subTest(target):
                link.symlink_to(target)
                self.assertEqual(self.reason(system, time.time_ns()), outside_sweep.NIX_LINK)
                link.unlink()
        (other / "result").symlink_to("/nixos/other")
        self.assertEqual(self.reason(other, time.time_ns()), "")

    def test_a_command_line_that_names_a_path_keeps_it(self) -> None:
        """A shell can make a folder below the path later. It has no file open in the path now."""
        texts = {"text": 'T="{}/later"; run "$T"', "with a space": "{}", "list": "[{}]", "sentence": "Read {}.",
                 "tilde": "ls ~/tilde", "old~": "ls {}/file", "variable": "ls $HOME/variable/x", "braces": "ls ${HOME}/braces"}
        folders = {name: self.folder(name) for name in texts}
        free = self.folder("free")
        command = [sys.executable, "-c", "import sys; _ = sys.stdin.read()",
                   *(text.replace("{}", str(folders[name])) for name, text in texts.items())]
        with (mock.patch.object(tmp_sweep, "process_uses_with_lsof", return_value=tmp_sweep.ProcessUsesKnown([])),
              mock.patch.object(Path, "home", return_value=self.root)):
            with subprocess.Popen(command, stdin=subprocess.PIPE) as program:
                uses = outside_sweep.used_files()
            reason = f"pid {program.pid} names it in its command line"
            self.assertEqual({name: uses.get(outside_sweep.file_id(folder)) for name, folder in folders.items()},
                             dict.fromkeys(folders, reason))
            self.assertNotIn(outside_sweep.file_id(free), uses)
            self.assertNotIn(outside_sweep.file_id(folders["text"]), outside_sweep.used_files())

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
                         {"copied": outside_sweep.CHANGED, "moved-here": outside_sweep.CHANGED, "kept": ""})

    def test_only_the_saved_results_of_cloud_tests_go_from_a_repository(self) -> None:
        state = ".claude/.git/worktrees/12"
        result, log = self.folder(f"{state}/cloud-gates/gate-1"), self.folder(f"{state}/logs")
        with mock.patch.object(Path, "home", return_value=self.root):
            self.assertEqual([self.reason(path, time.time_ns()) for path in (result, log)], ["", "it is in a Git repository"])

    def test_a_mount_and_a_session_keep_each_folder_above_them(self) -> None:
        mounted, session, free = self.folder("around/mounted"), self.folder("sessions/one"), self.folder("free")
        # The record of a session folder names its staff member. A folder can have another name than its row.
        by_name, by_owner, by_session = (self.folder(f"sessions/{name}") for name in ("unit-impl", "worktree-3", "worktree-4"))
        unreadable, ended = self.folder("sessions/unreadable"), self.folder("sessions/ended")
        for folder, owner, session_id in ((by_owner, "row", "old"), (by_session, "old", "now"), (unreadable, "old", "old"),
                                          (ended, "old", "old")):
            session_folder.write_record(folder, session_folder.staff_folder_record(owner, session_id))
        _ = session_folder.record_path(unreadable).write_text("{")
        home, temporary = self.folder("home"), self.folder("temporary")
        own = (home, self.folder("home/.claude"), self.folder(f"home/{removal_guard.LIST_DIRECTORY}"), temporary)
        with (mock.patch.object(Path, "home", return_value=home),
              mock.patch.object(outside_sweep, "TEMPORARY_ROOTS", (temporary,)),
              mock.patch.object(folder_publication, "linux_mount_points", return_value=(mounted / "file",)),
              mock.patch.object(tmp_sweep, "running_session_ids", return_value=frozenset({"id-1"})),
              mock.patch.object(session_folder, "configured_root", return_value=session.parent),
              mock.patch.object(session_folder, "folder_for", return_value=session),
              mock.patch.object(session_folder, "member_for", return_value=session_folder.Member("row", "unit-impl")),
              mock.patch.object(staff, "snapshot", return_value=SimpleNamespace(
                  rows=(), all_rows=(SimpleNamespace(id="row", current_session="now"),)))):
            protected = outside_sweep.protected_places()
        self.assertEqual([protected.reason(path, outside_sweep.file_id(path))
                          for path in (mounted / "file", mounted.parent, session, session.parent, by_name, by_owner, by_session,
                                       unreadable, free, ended)],
                         [outside_sweep.MUST_STAY] * 8 + ["", ""])
        for path in own:
            self.assertEqual(protected.reason(path, outside_sweep.file_id(path)), outside_sweep.MUST_STAY, path)
        for name in ("id-1", "claude-id-1.jsonl"):
            path = self.folder(f"other/{name}/part")
            self.assertEqual(protected.reason(path, outside_sweep.file_id(path)), outside_sweep.RUNNING_SESSION)
        found = outside_sweep.judge(self.root / "other", time.time_ns(), protected, {})
        self.assertEqual(found, outside_sweep.Staying(self.root / "other", outside_sweep.RUNNING_SESSION))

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

    def row(self, path: Path) -> removal_guard.ListedEntry:
        found = outside_sweep.judge(path, time.time_ns(), outside_sweep.Protected(), {})
        assert isinstance(found, outside_sweep.Going)
        listed = removal_guard.RemovalList(removal_guard.Tool.OUTSIDE)
        _ = listed.add_reviewed(path, found.size, outside_sweep.REASON, found.fingerprint)
        return listed.rows[path]

    @contextmanager
    def approved(self, *rows: removal_guard.ListedEntry) -> Generator[mock.Mock]:
        """Let a run in this process remove the rows. The mock reads the files in use."""
        numbers = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
        handlers = {number: signal.getsignal(number) for number in numbers}
        try:
            with (mock.patch.object(outside_sweep, "permission", return_value="the yes"),
                  mock.patch.object(outside_sweep, "approved_rows", return_value=rows),
                  mock.patch.object(outside_sweep, "protected_places", return_value=outside_sweep.Protected()),
                  mock.patch.object(outside_sweep, "used_files", return_value={}) as used):
                yield used
        finally:
            for number, handler in handlers.items():
                _ = signal.signal(number, handler)

    def run_remove(self) -> tuple[int, list[str]]:
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(output):
            status = outside_sweep.main(["remove"])
        return status, output.getvalue().splitlines()

    def test_a_locked_file_stays_until_its_lock_ends(self) -> None:
        """The scan of the processes can miss a program that has the lock."""
        path = self.root / "gate.lock"
        _ = path.write_text("")
        with self.approved(self.row(path)):
            with path.open("rb") as holder:
                fcntl.flock(holder, fcntl.LOCK_SH)
                self.assertEqual(self.run_remove(), (0, [f"stays {str(path)!r}: {outside_sweep.LOCKED}",
                                                         "0 removed, 0.00 GiB; 0 were gone; 1 stay"]))
            self.assertTrue(path.exists())
            self.assertEqual(self.run_remove()[1][0], f"removed {str(path)!r}")
        self.assertFalse(path.exists())

    def test_the_reads_are_made_again_after_a_long_check(self) -> None:
        """A program starts to use the folder, or the folder changes, while the program checks it."""
        folder = self.folder("folder")
        judge = outside_sweep.judge
        for name, reason in (("used", "works in it"), ("written", "changed before")):
            with self.subTest(name), self.approved(self.row(folder)) as used:
                def slow(*arguments: object, start: str = name, uses: mock.Mock = used) -> object:
                    found = judge(*arguments)  # pyright: ignore[reportArgumentType]
                    if start == "used":
                        uses.return_value = {outside_sweep.file_id(folder): "works in it"}
                    else:
                        _ = (folder / "new").write_text("new work")
                    time.sleep(0.05)
                    return found

                with mock.patch.object(outside_sweep, "judge", side_effect=slow):
                    status, lines = self.run_remove()
                self.assertEqual((status, lines[-1]), (0, "0 removed, 0.00 GiB; 0 were gone; 1 stay"))
                self.assertIn(reason, lines[0])
                self.assertEqual((folder / "file").read_text(), "folder")
        self.assertEqual((folder / "new").read_text(), "new work")

    def test_a_run_stops_before_the_next_removal(self) -> None:
        """A signal and a failed scan each end the run. The later paths have no check."""
        def stop_signal(_used: mock.Mock) -> None:
            os.kill(os.getpid(), signal.SIGTERM)

        def failed_scan(used: mock.Mock) -> None:
            used.side_effect = OSError("the scan failed")

        for name, stop, reason in (("signal", stop_signal, "a stop signal"), ("scan", failed_scan, "the scan failed")):
            first, second = self.folder(f"{name}/first"), self.folder(f"{name}/second")
            remove = outside_sweep.remove_path
            with self.subTest(name), self.approved(self.row(first), self.row(second)) as used:
                def then_stop(row: removal_guard.ListedEntry, reads: outside_sweep.NewestReads,
                              uses: mock.Mock = used) -> str:
                    result = remove(row, reads)
                    stop(uses)
                    reads.good_until = 0.0
                    return result

                with mock.patch.object(outside_sweep, "remove_path", side_effect=then_stop):
                    status, lines = self.run_remove()
                self.assertEqual((status, lines), (1, [
                    f"removed {str(first)!r}", f"outside sweep: stopped: {reason}; 1 paths have no check",
                    "1 removed, 0.00 GiB; 0 were gone; 0 stay"]))
                self.assertTrue(second.is_dir())

    def test_a_changed_yes_record_ends_the_run(self) -> None:
        path = self.folder("folder")
        row = self.row(path)
        with self.approved(row), mock.patch.object(outside_sweep, "permission", side_effect=["the yes", "another yes"]):
            status, lines = self.run_remove()
        self.assertEqual((status, lines[0]), (1, "outside sweep: stopped: the yes record changed; 1 paths have no check"))
        self.assertTrue(path.is_dir())

    def test_a_withdrawn_permission_ends_the_run_while_the_other_reads_still_count(self) -> None:
        first, second = self.folder("first"), self.folder("second")

        def permission() -> str:
            if not first.exists():
                raise outside_sweep.RunStopped("the kind is stopped")
            return "the yes"

        def long_scan() -> dict[outside_sweep.FileId, str]:
            time.sleep(0.5)
            return {}

        with (self.approved(self.row(first), self.row(second)) as used,
              mock.patch.object(outside_sweep, "permission", side_effect=permission)):
            used.side_effect = long_scan
            status, lines = self.run_remove()
        self.assertEqual((status, lines[1]), (1, "outside sweep: stopped: the kind is stopped; 1 paths have no check"))
        self.assertEqual(used.call_count, 1)
        self.assertTrue(second.is_dir())

    def test_a_stop_during_the_scan_ends_the_run(self) -> None:
        for name in ("signal", "yes"):
            with self.subTest(name), self.approved() as used:
                reads = outside_sweep.NewestReads(outside_sweep.permission())

                def scan(stop: str = name, reads: outside_sweep.NewestReads = reads) -> dict[outside_sweep.FileId, str]:
                    if stop == "signal":
                        reads.signal(signal.SIGTERM, None)
                    else:
                        _ = self.enterContext(mock.patch.object(outside_sweep, "permission", return_value="another yes"))
                    return {}

                used.side_effect = scan
                with self.assertRaises(outside_sweep.RunStopped):
                    reads.refresh()

    def test_a_fault_of_one_path_does_not_stop_the_next(self) -> None:
        """The reason can hold a file name that is not UTF-8."""
        first, second = self.folder("first"), self.folder("second")
        hold = build_folder_lock.folder_parent

        def folder_parent(path: Path, root: Path, *, create: bool) -> AbstractContextManager[int]:
            if path == first:
                raise ValueError("no checked name for " + os.fsdecode(b"a\xff"))
            return hold(path, root, create=create)

        with (self.approved(self.row(first), self.row(second)),
              mock.patch.object(build_folder_lock, "folder_parent", side_effect=folder_parent)):
            status, lines = self.run_remove()
        _ = "\n".join(lines).encode()
        self.assertEqual((status, lines[1:]), (0, [f"removed {str(second)!r}", "1 removed, 0.00 GiB; 0 were gone; 1 stay"]))
        self.assertIn("no checked name for a", lines[0])
        self.assertTrue(first.is_dir())


if __name__ == "__main__":
    _ = unittest.main()

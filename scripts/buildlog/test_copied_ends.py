"""A peer copy of a month file gets only its new rows, and it always stays equal to the source."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
from typing import override
import unittest
from unittest import mock

from scripts.buildlog import copied_ends, health, store, sync
from scripts.buildlog.test_index import point_root_at
from scripts.lib import test_hang_guard

MONTH = "natedev/2026-12.jsonl"
SAMPLES = "natedev/samples-2026-12.jsonl"
CI_MONTH = "ci/2026-12.jsonl"
PEER = f"test-mac:{sync.REMOTE_ROOT}"


def rows(first: int, last: int, word: str = "row") -> str:
    return "".join(json.dumps({"id": f"{word}-{number:04}"}) + "\n" for number in range(first, last))


class CopiedEndsTests(unittest.TestCase):
    root: Path = Path()
    peer: Path = Path()
    transfers: list[list[str]] = []
    failed_transfer: str = ""
    row_during_append: str = ""

    @override
    def setUp(self) -> None:
        temporary = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root, self.peer = temporary / "buildlog", temporary / "peer"
        self.peer.mkdir()
        self.transfers = []
        self.failed_transfer = ""
        self.row_during_append = ""
        point_root_at(self, self.root)
        self.enterContext(mock.patch.dict(os.environ, {"BUILDLOG_PEER": "test-mac"}))
        _ = self.enterContext(mock.patch.object(store, "host_name", return_value="natedev"))
        _ = self.enterContext(mock.patch.object(health, "write_snapshot"))
        _ = self.enterContext(mock.patch.object(sync, "run", side_effect=self.reply))
        for name in (MONTH, SAMPLES, CI_MONTH):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            _ = path.write_text(rows(0, 100))

    def reply(self, command: list[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        """Do the peer's part in a second folder with the real rsync."""
        if command[0] == "ssh":
            names = shlex.split(command[-1].partition("copied_ends.py ")[2])
            output = io.StringIO()
            with mock.patch.dict(os.environ, {"BUILDLOG_DIR": str(self.peer)}), redirect_stdout(output):
                _ = copied_ends.main(names)
            return subprocess.CompletedProcess(command, 0, "rc=0\n" + output.getvalue(), "")
        self.transfers.append(command)
        if self.failed_transfer and self.failed_transfer in command:
            return subprocess.CompletedProcess(command, 23, "", "fixture transfer failure")
        local = [f"{self.peer}/" if word == PEER else word for word in command]
        process = subprocess.Popen(local, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        output, errors = process.communicate(timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        if self.row_during_append and "--append" in command:
            with (self.root / MONTH).open("a") as handle:
                _ = handle.write(self.row_during_append)
        return subprocess.CompletedProcess(command, process.returncode, output, errors)

    def exchange(self, expected: int = 0) -> None:
        self.transfers = []
        with redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(sync.sync(), expected, printed.getvalue())

    def appended(self) -> list[str]:
        """Name the files that the exchange sent as new rows only."""
        return [word.partition("/./")[2] for command in self.transfers if "--append" in command
                for word in command if "/./" in word]

    def assert_copies_equal(self) -> None:
        for name in (MONTH, SAMPLES, CI_MONTH):
            self.assertEqual((self.peer / name).read_bytes(), (self.root / name).read_bytes(), name)

    def add_rows(self, name: str = MONTH) -> None:
        with (self.root / name).open("a") as handle:
            _ = handle.write(rows(100, 110))

    def replace_source(self, text: str) -> None:
        rewritten = self.root / "natedev/rewritten.tmp"
        _ = rewritten.write_text(text)
        os.replace(rewritten, self.root / MONTH)

    def test_only_grown_month_files_go_as_new_rows(self) -> None:
        self.exchange()
        self.assertEqual(self.appended(), [])
        self.assert_copies_equal()
        self.add_rows()
        self.add_rows(CI_MONTH)
        self.exchange()
        self.assertEqual(self.appended(), [CI_MONTH, MONTH])
        full_push = next(command for command in self.transfers if "--append" not in command and command[-1] == PEER)
        self.assertIn(f"--exclude=/{MONTH}", full_push)
        self.assertNotIn(f"--exclude=/{SAMPLES}", full_push)
        self.assert_copies_equal()

    def test_a_row_that_arrives_during_the_exchange_waits_for_the_next_exchange(self) -> None:
        self.exchange()
        self.add_rows()
        self.row_during_append = rows(110, 111)
        self.exchange()
        self.assertEqual((self.peer / MONTH).read_text(), rows(0, 110))
        self.row_during_append = ""
        self.exchange()
        self.assertEqual(self.appended(), [MONTH])
        self.assert_copies_equal()

    def test_a_changed_old_part_gets_a_full_copy(self) -> None:
        self.exchange()
        same_ends = rows(0, 40) + rows(40, 50, "new") + rows(50, 100)
        for text in (rows(0, 100, "new") + rows(100, 110), same_ends + rows(100, 120)):
            with self.subTest(text=text[:20]):
                self.assertNotEqual(text[:len(rows(0, 100))], rows(0, 100))
                self.replace_source(text)
                self.exchange()
                self.assertEqual(self.appended(), [])
                self.assert_copies_equal()

    def test_a_missing_or_damaged_copy_gets_a_full_copy(self) -> None:
        copy = self.peer / MONTH
        for damage in ("missing", "empty", "cut inside a row", "other rows", "longer"):
            with self.subTest(damage=damage):
                self.replace_source(rows(0, 100))
                self.exchange()
                match damage:
                    case "missing":
                        copy.unlink()
                    case "empty":
                        _ = copy.write_text("")
                    case "cut inside a row":
                        _ = copy.write_text(rows(0, 50)[:-5])
                    case "other rows":
                        _ = copy.write_text(rows(0, 50, "new"))
                    case _:
                        _ = copy.write_text(rows(0, 200))
                self.add_rows()
                self.exchange()
                self.assertEqual(self.appended(), [])
                self.assert_copies_equal()

    def test_a_shorter_copy_with_whole_rows_gets_the_rows_that_it_lacks(self) -> None:
        self.exchange()
        _ = (self.peer / MONTH).write_text(rows(0, 50))
        self.exchange()
        self.assertEqual(self.appended(), [MONTH])
        self.assert_copies_equal()

    def test_a_stopped_copy_shows_only_source_rows_and_the_next_exchange_completes_it(self) -> None:
        self.exchange()
        self.add_rows()
        source = (self.root / MONTH).read_bytes()
        self.failed_transfer = "--append"
        self.exchange(expected=1)
        with (self.peer / MONTH).open("ab") as handle:
            _ = handle.write(source[handle.tell():-7])
        shown = list(store.streamed_rows(self.peer / MONTH))
        self.assertEqual(shown, list(store.streamed_rows(self.root / MONTH))[:len(shown)])
        self.assertEqual(len(shown), 109)
        self.failed_transfer = ""
        self.exchange()
        self.assertEqual(self.appended(), [])
        self.assert_copies_equal()

    def test_a_copied_unfinished_row_that_the_source_cut_gets_a_full_copy(self) -> None:
        with (self.root / MONTH).open("a") as handle:
            _ = handle.write('{"id":"unfinished')
        self.exchange()
        self.assert_copies_equal()
        for number in range(20):
            store.append_line(self.root / MONTH, {"id": f"later-{number}"})
        self.exchange()
        self.assertEqual(self.appended(), [])
        self.assert_copies_equal()

    def test_a_failed_exchange_keeps_the_sent_files_and_a_peer_without_the_reply_gets_full_copies(self) -> None:
        self.exchange()
        self.add_rows()
        with mock.patch.object(copied_ends, "main", return_value=2):
            self.exchange()
        self.assertEqual(self.appended(), [])
        self.assert_copies_equal()
        previous = sync.read_status("test-mac")
        assert isinstance(previous, sync.SyncStatus)
        self.add_rows()
        _ = (self.root / "natedev/2026-11.jsonl").write_text(rows(0, 1))
        self.failed_transfer = "--append"
        self.exchange(expected=1)
        self.assertEqual(len(self.transfers), 2)
        self.assertIn("--append", self.transfers[0])
        self.assertEqual(self.transfers[1][-2:], [PEER, f"{self.root}/"])
        status = sync.read_status("test-mac")
        assert isinstance(status, sync.SyncStatus)
        self.assertFalse(status.ok)
        self.assertEqual(status.sent_files, previous.sent_files)
        self.failed_transfer = ""
        self.exchange()
        self.assertEqual(self.appended(), [MONTH])
        self.assert_copies_equal()

    def test_an_unreadable_reply_gives_no_end(self) -> None:
        self.assertEqual(copied_ends.read_reply(
            'rc=0\ncopied-end {\ncopied-end ["a", "1", "x"]\ncopied-end ["b", 5, "7b:7b"]\n'),
            {"b": copied_ends.CopiedEnd(5, "7b:7b")})


if __name__ == "__main__":
    _ = unittest.main()

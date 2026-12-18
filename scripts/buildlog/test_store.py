#!/usr/bin/env python3
"""Tests for the permanent sample file's placement beside step records."""

from __future__ import annotations

import fcntl
import io
import json
import os
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, cast, override
from unittest import mock

from scripts.buildlog import store
from scripts.buildlog.test_index import use_test_log

use_test_log()


class StoreTests(unittest.TestCase):
    root: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "buildlog"

    def test_error_log_escapes_a_filename_that_its_encoding_cannot_write(self) -> None:
        open_file = Path.open

        def open_ascii(path: Path, mode: str, *, errors: str | None = None) -> IO[str]:
            self.assertEqual(mode, "a")
            return open_file(path, "a", encoding="ascii", errors=errors)

        with mock.patch.dict(os.environ, {"BUILDLOG_DIR": str(self.root)}), \
                mock.patch.object(Path, "open", autospec=True, side_effect=open_ascii):
            store.note_error("Could not write café.log")
        self.assertIn(r"Could not write caf\xe9.log", (self.root / store.ERRORS_NAME).read_text(encoding="ascii"))

    def test_locked_rows_read_whole_objects_from_the_offset_and_ignore_an_absent_file(self) -> None:
        path = self.root / "history.jsonl"
        self.assertEqual(list(store.locked_rows(path)), [])
        path.parent.mkdir(parents=True)
        first = b'{"id":"first"}\n'
        damaged = b'broken\nnull\n[]\n{"id":"\xff"}\n'
        _ = path.write_bytes(first + damaged + b'{"id":"last"}\n{"id":"unfinished"}')
        for start, expected in ((0, [{"id": "first"}, {"id": "last"}]),
                                (len(first), [{"id": "last"}]),
                                (2, [{"id": "last"}]),
                                (path.stat().st_size, [])):
            with self.subTest(start=start):
                self.assertEqual(list(store.locked_rows(path, start)), expected)

    def test_streamed_rows_read_whole_objects_skip_rows_that_cannot_match_and_ignore_an_absent_file(self) -> None:
        path = self.root / "history.jsonl"
        self.assertEqual(list(store.streamed_rows(path)), [])
        path.parent.mkdir(parents=True)
        _ = path.write_bytes(b'{"id":"first"}\nbroken\nnull\n[]\n{"id":"\xff"}\n{"id":"last"}\n{"id":"unfinished"}')
        self.assertEqual(list(store.streamed_rows(path)), [{"id": "first"}, {"id": "last"}])
        self.assertEqual(list(store.streamed_rows(path, lambda line: b"last" in line)), [{"id": "last"}])

    def test_streamed_rows_stop_at_the_row_end_captured_before_the_read(self) -> None:
        path = self.root / "history.jsonl"
        path.parent.mkdir(parents=True)
        _ = path.write_bytes(b'{"id":"first"}\n{"id":"second"}\n')
        rows = store.streamed_rows(path)
        self.assertEqual(next(rows), {"id": "first"})
        store.append_line(path, {"id": "appended"})
        self.assertEqual(list(rows), [{"id": "second"}])

    def test_rows_in_order_start_at_the_first_reached_row_and_skip_rows_that_cannot_match(self) -> None:
        path = self.root / "history.jsonl"
        self.assertEqual(list(store.locked_rows_in_order(path, lambda _row: True, lambda _line: True)), [])
        path.parent.mkdir(parents=True)
        rows = [{"at": at, "name": "even" if at % 2 == 0 else "odd"} for at in range(1, 30)]
        _ = path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows) + b'{"at": 30')

        def ats(first: int, name: bytes = b"") -> list[object]:
            return [row["at"] for row in store.locked_rows_in_order(
                path, lambda row: cast(int, row["at"]) >= first, lambda line: name in line)]

        for first in (0, 1, 2, 15, 29, 30):
            with self.subTest(first=first):
                self.assertEqual(ats(first), list(range(max(first, 1), 30)))
        self.assertEqual(ats(20, b'"even"'), [20, 22, 24, 26, 28])

    def test_rows_in_order_count_an_unreadable_row_as_reached(self) -> None:
        path = self.root / "history.jsonl"
        path.parent.mkdir(parents=True)
        # The first probe lands on the damaged row, so the search keeps it and the row after it.
        _ = path.write_bytes(b'{"at": 1}\n{"at": 2}\nbroken\n{"at": 3}\n{"at": 9}\n')
        found = [row["at"] for row in store.locked_rows_in_order(
            path, lambda row: cast(int, row["at"]) >= 5, lambda _line: True)]
        self.assertEqual(found, [3, 9])

    def test_locked_rows_wait_for_an_appender_then_release_before_decoding(self) -> None:
        path = self.root / "history.jsonl"
        path.parent.mkdir(parents=True)
        flock = fcntl.flock
        with path.open("wb", buffering=0) as appender:
            flock(appender.fileno(), fcntl.LOCK_EX)
            _ = appender.write(b'{"id":"before"}\n')

            def acquire_after_append(fd: int, operation: int) -> None:
                if operation == fcntl.LOCK_UN:
                    flock(fd, operation)
                    return
                self.assertEqual(operation, fcntl.LOCK_SH)
                with self.assertRaises(BlockingIOError):
                    flock(fd, operation | fcntl.LOCK_NB)
                _ = appender.write(b'{"id":"after"}\n')
                flock(appender.fileno(), fcntl.LOCK_UN)
                flock(fd, operation)

            decode = json.loads

            def decode_without_lock(raw: str | bytes | bytearray) -> object:
                with path.open("rb") as contender:
                    flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return cast(object, decode(raw))

            iterator = store.locked_rows(path)
            try:
                with mock.patch.object(fcntl, "flock", side_effect=acquire_after_append), \
                        mock.patch.object(json, "loads", side_effect=decode_without_lock):
                    self.assertEqual(next(iterator), {"id": "before"})
                store.append_line(path, {"id": "later"})
                self.assertEqual(list(iterator), [{"id": "after"}])
            finally:
                _ = list(iterator)
            with path.open("rb") as contender:
                flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_sample_record_lands_in_separate_host_month_file(self) -> None:
        epoch = datetime(2026, 10, 2, 12, tzinfo=UTC).timestamp()
        with mock.patch.dict(os.environ, {"BUILDLOG_DIR": str(self.root)}):
            path = store.sample_file("natedev", epoch)
            self.assertEqual(path, self.root / "natedev" / "samples-2026-10.jsonl")
            self.assertNotEqual(path, store.host_file("natedev", epoch))
            record: dict[str, object] = {"kind": "sample", "host": "natedev", "at": store.utc_iso(epoch)}
            store.append_line(path, record)
            self.assertEqual(cast(dict[str, object], json.loads(path.read_text())), record)
            self.assertFalse(store.host_file("natedev", epoch).exists())

    def test_first_append_syncs_the_parent_before_writing_the_row(self) -> None:
        path = self.root / "natedev" / "2026-10.jsonl"
        fsync = os.fsync
        synced: list[tuple[Path, bytes]] = []

        def record_sync(fd: int) -> None:
            inode = os.fstat(fd)
            target = path if os.path.samestat(inode, path.stat()) else path.parent
            self.assertTrue(os.path.samestat(inode, target.stat()))
            synced.append((target, path.read_bytes()))
            fsync(fd)

        with mock.patch.object(os, "fsync", side_effect=record_sync):
            store.append_line(path, {"id": "first"})
            store.append_line(path, {"id": "second"})

        first = b'{"id":"first"}\n'
        self.assertEqual(synced, [(path.parent, b""), (path, first), (path, first + b'{"id":"second"}\n')])

    def test_failed_parent_sync_leaves_an_empty_log_for_retry(self) -> None:
        path = self.root / "natedev" / "2026-10.jsonl"
        row = {"id": "first"}
        fsync = os.fsync
        parent_syncs = 0

        def fail_first_parent_sync(fd: int) -> None:
            nonlocal parent_syncs
            if os.path.samestat(os.fstat(fd), path.parent.stat()):
                parent_syncs += 1
                if parent_syncs == 1:
                    raise OSError("fixture parent sync failed")
            fsync(fd)

        with mock.patch.object(os, "fsync", side_effect=fail_first_parent_sync):
            with self.assertRaisesRegex(OSError, "fixture parent sync failed"):
                store.append_line(path, row)
            self.assertEqual(path.read_bytes(), b"")
            store.append_line(path, row)

        self.assertEqual(parent_syncs, 2)
        self.assertEqual(path.read_bytes(), b'{"id":"first"}\n')

    def test_append_discards_an_unfinished_tail_before_the_next_row(self) -> None:
        path = self.root / "natedev" / "2026-10.jsonl"
        path.parent.mkdir(parents=True)
        for tail in (b'{"id":"cut"', b'{"id":"complete"}'):
            with self.subTest(tail=tail):
                _ = path.write_bytes(tail)
                store.append_line(path, {"id": "next"})
                self.assertEqual(path.read_bytes(), b'{"id":"next"}\n')

    def test_append_discards_a_failed_short_write_and_keeps_every_line_parseable(self) -> None:
        path = self.root / "natedev" / "2026-10.jsonl"
        old_rows = [{"id": "old-one"}, {"id": "old-two"}]
        for row in old_rows:
            store.append_line(path, row)
        prefix = path.read_bytes()
        write = os.write
        wrote_fragment = False

        def fail_after_fragment(fd: int, data: bytes | memoryview) -> int:
            nonlocal wrote_fragment
            if wrote_fragment:
                raise OSError("fixture disk full after a short write")
            wrote_fragment = True
            return write(fd, bytes(data)[:7])

        with mock.patch.object(os, "write", side_effect=fail_after_fragment):
            with self.assertRaisesRegex(OSError, "fixture disk full"):
                store.append_line(path, {"id": "interrupted"})
        self.assertEqual(path.read_bytes(), prefix + b'{"id":"')

        store.append_line(path, {"id": "next"})
        contents = path.read_bytes()
        self.assertEqual(contents, prefix + b'{"id":"next"}\n')
        self.assertEqual([cast(dict[str, object], json.loads(line)) for line in contents.splitlines()],
                         [*old_rows, {"id": "next"}])

    def test_whole_rows_skip_damaged_nonobject_and_partial_rows_from_the_offset(self) -> None:
        path = self.root / "history.jsonl"
        path.parent.mkdir(parents=True)
        first = b'{"id":"first"}\n'
        fragment = b'broken {"id":"fragment"}\n'
        _ = path.write_bytes(first + fragment + b'{"id":"\xff"}\n'
                             + b'[{"id":"list"}]\n' + b'{"id":"last"}\n' + b'{"id":"cut"}')
        cases = ((0, [{"id": "first"}, {"id": "last"}]),
                 (len(first) + len(b"broken "), [{"id": "last"}]),
                 (len(first) + len(fragment), [{"id": "last"}]))
        for start, expected in cases:
            with self.subTest(start=start), path.open("rb") as handle:
                fcntl.flock(handle, fcntl.LOCK_SH)
                self.assertEqual(list(store.whole_rows(handle, start)), expected)

    def test_append_keeps_whole_rows_before_a_long_unfinished_tail(self) -> None:
        path = self.root / "natedev" / "2026-10.jsonl"
        store.append_line(path, {"id": "old"})
        prefix = path.read_bytes()
        with path.open("ab") as handle:
            tail = b'{"id":"cut","padding":"' + b"x" * (1024 * 1024 + 7)
            self.assertEqual(handle.write(tail), len(tail))

        store.append_line(path, {"id": "next"})

        self.assertEqual(path.read_bytes(), prefix + b'{"id":"next"}\n')

    def test_whole_rows_uses_block_reads_on_an_unbuffered_handle(self) -> None:
        path = self.root / "history.jsonl"
        rows = [{"id": index, "text": "Δ" * 80} for index in range(2000)]
        path.parent.mkdir(parents=True)
        _ = path.write_bytes(b"".join((json.dumps(row) + "\n").encode() for row in rows))

        class CountingReader(io.FileIO):
            reads: int = 0

            @override
            def read(self, size: int | None = -1) -> bytes:
                self.reads += 1
                return super().read(size)

        with CountingReader(path, "r") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            self.assertEqual(list(store.whole_rows(handle, 0)), rows)
            self.assertLessEqual(handle.reads, 2, "the reader must not read once per byte or row")

    def test_short_reads_during_tail_repair_preserve_whole_rows(self) -> None:
        path = self.root / "natedev" / "2026-10.jsonl"
        path.parent.mkdir(parents=True)
        read = os.read
        for empty_tail_read in (False, True):
            with self.subTest(empty_tail_read=empty_tail_read):
                _ = path.write_bytes(b'{"id":"kept"}\n{"id":"cut')
                read_sizes: list[int] = []

                def short_read(fd: int, size: int) -> bytes:
                    read_sizes.append(size)
                    return read(fd, 0 if empty_tail_read and size == 1 else min(size, 4))

                with mock.patch.object(os, "read", side_effect=short_read):
                    store.append_line(path, {"id": "next"})

                self.assertTrue(read_sizes, "tail repair must inspect the existing file")
                self.assertEqual(path.read_bytes(), b'{"id":"kept"}\n{"id":"next"}\n')

    def test_append_reads_only_the_tail_byte_and_keeps_the_lock_through_fsync(self) -> None:
        path = self.root / "natedev" / "2026-10.jsonl"
        path.parent.mkdir(parents=True)
        _ = path.write_bytes(b'{"id":"old"}\n')
        read, write, fsync = os.read, os.write, os.fsync
        read_sizes: list[int] = []
        writes: list[bytes] = []
        synced: list[int] = []

        def assert_locked() -> None:
            with path.open("rb") as contender:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        def read_tail(fd: int, size: int) -> bytes:
            assert_locked()
            read_sizes.append(size)
            return read(fd, size)

        def short_write(fd: int, data: bytes | memoryview) -> int:
            assert_locked()
            fragment = bytes(data)[:3]
            writes.append(fragment)
            return write(fd, fragment)

        def sync_locked(fd: int) -> None:
            assert_locked()
            synced.append(fd)
            fsync(fd)

        with mock.patch.object(os, "read", side_effect=read_tail), \
             mock.patch.object(os, "write", side_effect=short_write), \
             mock.patch.object(os, "fsync", side_effect=sync_locked):
            store.append_line(path, {"id": "next"})

        self.assertEqual(read_sizes, [1])
        self.assertGreater(len(writes), 1)
        self.assertEqual(len(synced), 1)
        self.assertEqual(path.read_bytes(), b'{"id":"old"}\n{"id":"next"}\n')


if __name__ == "__main__":
    _ = unittest.main()

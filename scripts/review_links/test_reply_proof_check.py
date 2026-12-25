"""Test the fact of a complete reply proof move and the check of the notes after a server start."""
from __future__ import annotations

import json
import os
import threading
import time
import unittest
from collections.abc import Callable, Generator, Iterable
from contextlib import AbstractContextManager, contextmanager, nullcontext, redirect_stderr
from io import StringIO
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.list_stop import admission
from scripts.production import list_records, list_settings, record_store, staff
from scripts.production.issues import Issue
from scripts.production.staff_test_support import fixture_member
from scripts.review_links import change_page, list_page, new_item_dialog, reply_proofs, review_page, review_submissions, serve
from scripts.review_links.review_links_test_support import ReviewLinksServerFixture, setUpModule as setUpModule
from scripts.review_links.server_test_support import ReviewLinksTestServer, started_review_server
from scripts.review_links.test_review_submissions import request

LOOK_FAILURE = "review-links reply proof check: the look at the notes failed."
MOVE_FAILURE = "review-links reply proof check: the reply proof move failed."
MARGIN_NS = review_submissions._CHANGE_TIME_MARGIN_NS  # pyright: ignore[reportPrivateUsage]
HOUR_NS = 3600 * 1_000_000_000


class ReplyProofCheckTests(ReviewLinksServerFixture):
    _saved: review_submissions.SavedSubmission | None = None

    @property
    def saved(self) -> review_submissions.SavedSubmission:
        assert self._saved is not None
        return self._saved

    @override
    def setUp(self) -> None:
        super().setUp()
        owner = fixture_member("producer", name="proof-check")
        _ = self.enterContext(patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((owner,))))
        self._saved = review_submissions.submit(
            request(new_item_dialog.SubmissionKind.INVESTIGATION, recipient=owner.id))
        _ = self.enterContext(patch.object(serve, "loaded_module_stamps", return_value={}))
        _ = self.enterContext(patch.object(change_page, "recover_pending"))
        _ = self.enterContext(patch.object(list_page, "recover_pending"))

    def start(self) -> serve.ReviewLinksServer:
        """Start a server, let its start threads end, and close it."""
        with started_review_server(("127.0.0.1", 0), self.root, initialize_review=True) as server:
            return server

    @contextmanager
    def unreadable_note(self) -> Generator[None]:
        read_header: Callable[[Path], Issue] = review_submissions._proof_move_header  # pyright: ignore[reportPrivateUsage]

        def refuse(path: Path) -> Issue:
            if path == self.saved.path:
                raise PermissionError("Cannot read the note.")
            return read_header(path)

        # The check opens only a note that changed after the last complete scan.
        self.saved.path.touch()
        with patch.object(review_submissions, "_proof_move_header", side_effect=refuse):
            yield

    @staticmethod
    def clock(now: int) -> AbstractContextManager[object]:
        return patch.object(review_submissions, "_clock_ns", return_value=now)

    @staticmethod
    def saved_time() -> int:
        fact = cast(dict[str, object], json.loads(review_submissions.proof_move_fact_path().read_bytes()))
        checked = fact["checked_ns"]
        assert isinstance(checked, int)
        return checked

    def move(self) -> None:
        _ = review_submissions.move_reply_proofs(review_submissions.LocalProofMove(self.root), dry_run=False)

    def check(self) -> tuple[bool, list[Path]]:
        """Return the result of a complete check and the notes that it opened."""
        read_header: Callable[[Path], Issue] = review_submissions._proof_move_header  # pyright: ignore[reportPrivateUsage]
        opened: list[Path] = []

        def observe(path: Path) -> Issue:
            opened.append(path)
            return read_header(path)

        with patch.object(review_submissions, "_proof_move_header", side_effect=observe):
            return review_submissions.legacy_reply_proof_returned(stopping=lambda: False), opened

    def assert_moved(self, clean: bytes) -> None:
        self.assertTrue(self.saved.path.read_bytes() == clean)
        self.assertTrue(reply_proofs.path_for(self.saved.details.proof_identity(self.saved.id)).exists())
        self.assertTrue(review_submissions.reply_proofs_moved())

    def test_the_first_start_moves_the_proof_and_saves_the_fact(self) -> None:
        _, _, clean = self.put_legacy_reply_proof_in_note(self.saved)
        self.assertFalse(review_submissions.reply_proofs_moved())
        server = self.start()
        self.assertIsNone(server.reply_proof_check)
        self.assert_moved(clean)

    def test_a_failed_first_move_saves_no_fact_and_refuses_the_start(self) -> None:
        with (self.unreadable_note(), patch.object(serve.ReviewLinksServer, "server_bind") as bind,
              self.assertRaisesRegex(OSError, "Cannot start Review links because the reply proof move failed.")):
            _ = self.start()
        bind.assert_not_called()
        self.assertFalse(review_submissions.reply_proofs_moved())

    def test_a_fact_that_the_server_cannot_save_does_not_refuse_the_start(self) -> None:
        _, _, clean = self.put_legacy_reply_proof_in_note(self.saved)
        fact = review_submissions.proof_move_fact_path()
        fact.mkdir()
        with redirect_stderr(StringIO()) as errors:
            _ = self.start()
        self.assertTrue(self.saved.path.read_bytes() == clean)
        self.assertEqual(errors.getvalue().count("review-links reply proof fact: "), 1)
        self.assertFalse(review_submissions.reply_proofs_moved())

    def test_the_second_start_reads_the_notes_only_in_the_thread_without_the_move(self) -> None:
        _ = self.start()
        readers: list[str] = []
        scan = record_store.local_review_paths

        def observe(extra_roots: Iterable[Path] = ()) -> Generator[Path]:
            readers.append(threading.current_thread().name)
            yield from scan(extra_roots)

        with (patch.object(record_store, "local_review_paths", side_effect=observe),
              patch.object(review_submissions, "move_reply_proofs") as move):
            _ = self.start()
        self.assertEqual(readers, ["Reply proof check"])
        move.assert_not_called()
        self.assertTrue(review_submissions.reply_proofs_moved())

    def test_the_thread_moves_a_proof_that_comes_back(self) -> None:
        _ = self.start()
        _, _, clean = self.put_legacy_reply_proof_in_note(self.saved)
        # A backup can keep the old modification time of the note, but the change time is new.
        os.utime(self.saved.path, (0, 0))
        server = self.start()
        self.assertIsNotNone(server.reply_proof_check)
        self.assert_moved(clean)

    def test_the_check_opens_only_a_note_that_is_not_older_than_the_saved_time(self) -> None:
        changed = self.saved.path.stat().st_ctime_ns
        with self.clock(changed + MARGIN_NS):
            self.move()
            self.assertEqual(self.saved_time(), changed)
            returned, opened = self.check()
        self.assertFalse(returned)
        self.assertIn(self.saved.path, opened)
        with self.clock(changed + HOUR_NS):
            self.assertFalse(self.check()[0])
            self.assertEqual(self.saved_time(), changed + HOUR_NS - MARGIN_NS)
        with self.clock(changed + 2 * HOUR_NS):
            self.assertEqual(self.check(), (False, []))
            self.assertEqual(self.saved_time(), changed + 2 * HOUR_NS - MARGIN_NS)

    def test_a_note_that_vanishes_during_the_check_is_no_failure(self) -> None:
        self.move()
        self.saved.path.touch()
        # A writer removes the note at the read and makes it again at once, as git checkout does.
        with patch.object(review_submissions, "_proof_move_header", side_effect=FileNotFoundError) as read:
            self.assertFalse(review_submissions.legacy_reply_proof_returned(stopping=lambda: False))
        read.assert_called_with(self.saved.path)
        self.assertTrue(review_submissions.reply_proofs_moved())

    def test_a_saved_time_in_the_future_is_no_fact(self) -> None:
        changed = self.saved.path.stat().st_ctime_ns
        with self.clock(changed + HOUR_NS):
            self.move()
            self.assertTrue(review_submissions.reply_proofs_moved())
        with self.clock(changed):
            self.assertFalse(review_submissions.reply_proofs_moved())

    def test_a_note_that_a_moved_family_keeps_is_found_one_time(self) -> None:
        self.move()
        proof, _, _ = self.put_legacy_reply_proof_in_note(self.saved)
        kept = self.saved.path.read_bytes()
        changed = self.saved.path.stat().st_ctime_ns
        keeper = staff.snapshot().rows[0].id
        list_settings.write_routes(list_records.folder(keeper),
                                   {list_settings.Family.INVESTIGATIONS: list_settings.Route.MOVED})
        with patch.object(staff, "list_keeper_id", return_value=keeper):
            self.assertTrue(self.check()[0])
            with self.clock(changed + HOUR_NS):
                self.move()
            self.assertTrue(self.saved.path.read_bytes() == kept)
            self.assertEqual(reply_proofs.read(self.saved.details.proof_identity(self.saved.id)).reply, proof)
            with self.clock(changed + 2 * HOUR_NS):
                self.assertEqual(self.check(), (False, []))
        self.assertTrue(self.saved.path.read_bytes() == kept)

    def test_a_list_stop_leaves_the_move_to_the_next_start(self) -> None:
        _ = self.start()
        _, _, clean = self.put_legacy_reply_proof_in_note(self.saved)
        legacy = self.saved.path.read_bytes()
        with patch.object(self.server, "list_operation", return_value=nullcontext(admission.Admission.STOPPED)):
            self.server.check_reply_proofs()
        self.assertTrue(self.saved.path.read_bytes() == legacy)
        self.assertFalse(review_submissions.proof_move_fact_path().exists())
        self.assertIsNone(self.start().reply_proof_check)
        self.assert_moved(clean)

    def test_a_failure_in_the_thread_is_one_line_and_removes_the_fact(self) -> None:
        _ = self.start()
        with self.unreadable_note():
            with (redirect_stderr(StringIO()) as errors,
                  started_review_server(("127.0.0.1", 0), self.root, initialize_review=True) as server):
                loop = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                loop.start()
                try:
                    with patch.object(self, "port", server.server_port):
                        self.assertEqual(self.request(review_page.PAGE_PATH).status, 200)
                finally:
                    server.shutdown()
                    loop.join(TEST_HANG_GUARD_SECS)
            lines = [line for line in errors.getvalue().splitlines() if "reply proof" in line]
            self.assertEqual(lines, [f"{LOOK_FAILURE} {str(self.saved.path)!r}: Cannot read the Review discovery input."])
            self.assertFalse(review_submissions.proof_move_fact_path().exists())
            with self.assertRaisesRegex(OSError, "Cannot start Review links"):
                _ = self.start()

    def test_a_failed_move_in_the_thread_removes_the_fact(self) -> None:
        _ = self.start()
        _ = self.put_legacy_reply_proof_in_note(self.saved)
        legacy = self.saved.path.read_bytes()
        with (redirect_stderr(StringIO()) as errors,
              patch.object(review_submissions, "move_reply_proofs", side_effect=ValueError("private words"))):
            _ = self.start()
        self.assertEqual([line for line in errors.getvalue().splitlines() if "reply proof" in line], [MOVE_FAILURE])
        self.assertTrue(self.saved.path.read_bytes() == legacy)
        self.assertFalse(review_submissions.proof_move_fact_path().exists())

    def test_a_damaged_fact_is_no_fact(self) -> None:
        _ = self.start()
        fact = review_submissions.proof_move_fact_path()
        complete = fact.read_bytes()
        fields = cast(dict[str, object], json.loads(complete))
        wrong_times = [json.dumps({**fields, "checked_ns": value}).encode() for value in (None, True, "1", 1.5)]
        for damaged in (b"", complete[:-2], b"\xff", b"[]\n", *wrong_times):
            with self.subTest(fact=damaged):
                _ = fact.write_bytes(damaged)
                self.assertFalse(review_submissions.reply_proofs_moved())
        self.assertIsNone(self.start().reply_proof_check)
        self.assertTrue(review_submissions.reply_proofs_moved())

    def test_a_changed_vault_list_or_move_version_needs_a_new_move(self) -> None:
        _ = self.start()
        vaults = record_store.configured_review_vaults()
        with patch.object(record_store, "configured_review_vaults", return_value=(*vaults, self.root / "second-vault")):
            self.assertFalse(review_submissions.reply_proofs_moved())
        with patch.object(review_submissions, "_PROOF_MOVE_VERSION", 0):
            self.assertFalse(review_submissions.reply_proofs_moved())
        self.assertTrue(review_submissions.reply_proofs_moved())

    def test_a_close_ends_the_check_and_keeps_the_fact(self) -> None:
        _ = self.start()
        fact = review_submissions.proof_move_fact_path().read_bytes()
        reading = threading.Event()

        def many_notes() -> Generator[Path]:
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            while time.monotonic() < deadline:
                yield self.saved.path
                reading.set()
            raise AssertionError("The close did not end the check.")

        with (redirect_stderr(StringIO()) as errors,
              patch.object(record_store, "local_review_paths", side_effect=many_notes)):
            with ReviewLinksTestServer(("127.0.0.1", 0), self.root, initialize_review=True) as server:
                self.assertTrue(reading.wait(TEST_HANG_GUARD_SECS))
            check = server.reply_proof_check
            assert check is not None
            check.join(TEST_HANG_GUARD_SECS)
        self.assertFalse(check.is_alive())
        self.assertNotIn("eply proof", errors.getvalue())
        self.assertEqual(review_submissions.proof_move_fact_path().read_bytes(), fact)


if __name__ == "__main__":
    _ = unittest.main()

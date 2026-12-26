"""Exercise the change writers with a temporary List and a fixed source table."""
from __future__ import annotations

import gc
import json
import os
import shutil
import sys
import weakref
import zlib
from collections.abc import Callable, Generator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from contextvars import Context
from dataclasses import replace
from datetime import datetime
from io import StringIO
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, current_thread
from typing import cast, override
from unittest import mock
from unittest.mock import patch
from zoneinfo import ZoneInfo

from scripts.agents.remote import local_machine
from scripts.lib import after_locks, conf, file_lock, urgency
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import change_move, change_review as review, change_routing, delivery_store, item_changes, next_item
from scripts.production import list_exchange, list_records as records, list_settings, new_records, old_changes, record_store, the_list
from scripts.production import proposal_issue, proposal_move, tidy_wrapped
from scripts.production import staff, unrouted_alert, update_registration
from scripts.production.item_refs import Visible
from scripts.production.staff_test_support import production_staff_record
from scripts.production.test_change_review import run
from scripts.production.test_change_move import ANSWER, ASK, KEY, MOMENT, QUESTION, REPLY, SLOT, row, table
from scripts.review_links import decision_store, new_item_dialog, reply_proofs, review_items, review_submissions
from scripts.review_links import answer_sources, change_page, image_store, review_actions, review_events, review_later
from scripts.review_links.list_page_test_support import DWIGHT, MORTY, OWNER, ListPageFixture


type HeldChange = tuple[str, dict[str, str]] | item_changes.NoChangeHolder


def registered_question() -> update_registration.QuestionRecord:
    members = staff.snapshot()
    record = update_registration.QuestionRecord(the_list.allocate_question(OWNER.id, members), MORTY.id, OWNER.id,
        update_registration.OutstandingItem(since=MOMENT.strftime("%Y-%m-%dT%H:%M"), text="Choose a switch",
                                            asked_by=OWNER.id, question="Which switch?", review_id="Q1"), "open")
    answer_sources.create_question(record, members)
    return record


class TableCloseTests(ListPageFixture):
    path: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.path = review.list_file(OWNER.name)
        self.path.parent.mkdir(exist_ok=True)
        _ = self.enterContext(patch.object(change_routing.StaffRouting, "production", return_value=self.root))
        _ = self.enterContext(patch.object(review, "end_row_scratch", return_value=[]))

    def link_rows(self, item: records.ListItem, *numbers: str) -> None:
        _ = self.path.write_text(table(*(row(number, item) for number in numbers)))
        _ = the_list.link(MORTY.id, item.id, [f"{OWNER.name}/{number}" for number in numbers], source=OWNER.name)

    def test_answer_by_key_records_the_session_on_the_table(self) -> None:
        record = registered_question()
        self.link_rows(records.load_question_item(record.path), "C1")
        argv = ["update_registration.py", "answer", "--production", MORTY.id, "--key", update_registration.open_item_key(record)]
        with (patch.object(sys, "argv", argv), patch.object(staff, "caller_identity", return_value=OWNER.current_session),
              redirect_stdout(StringIO()) as output):
            result = update_registration.main()
        self.assertEqual(result, 0, output.getvalue())
        self.assertIs(records.load_question_item(record.path).state, records.ItemState.CLOSED)
        saved, = review.review_snapshot(self.path).reviewed
        event, = review_events.decode(saved["Review log"])
        self.assertEqual((saved["Verdict"], event.who, event.words), ("works", f"nate, recorded by {OWNER.name}", "works"))

    def test_a_bad_table_row_does_not_stop_the_next_verdict(self) -> None:
        item = self.add("Check both switches")
        self.link_rows(item, "C1", "C2")
        resolve = review.resolve_row

        def read_row(number: str, *, review_list: Path) -> review.ReviewRowTarget:
            if number == "C1":
                raise KeyError("old column")
            return resolve(number, review_list=review_list)

        with patch.object(review, "resolve_row", read_row), redirect_stderr(StringIO()) as error:
            closed = the_list.close(MORTY.id, item.id, "Done.", source=OWNER.name)
        self.assertIs(closed.state, records.ItemState.CLOSED)
        self.assertIn(f"{KEY}: KeyError: 'old column'", error.getvalue())
        saved, = review.review_snapshot(self.path).reviewed
        self.assertEqual((saved["#"], saved["Verdict"]), ("C2", "works"))

    def test_the_table_checks_the_saved_close_again(self) -> None:
        for reason in ("reopened", "unreadable"):
            with self.subTest(reason=reason), redirect_stderr(StringIO()) as error:
                item = self.add("Check the switch")
                self.link_rows(item, "C" + item.id[1:])
                with ExitStack() as locks, after_locks.lock_scope():
                    closed = the_list.close(MORTY.id, item.id, "Done.", source=OWNER.name)
                    if reason == "reopened":
                        _ = the_list.reopen(MORTY.id, item.id, source=OWNER.name)
                    else:
                        _ = locks.enter_context(patch.object(records, "load", side_effect=OSError("read failed")))
                self.assertIs(closed.state, records.ItemState.CLOSED)
                warning = f"{item.id}: cannot read the item to save Works for its changes: read failed"
                expected = [] if reason == "reopened" else [warning]
                self.assertEqual(error.getvalue().splitlines(), expected)
                self.assertEqual([entry["#"] for entry in review.pending(self.path)], ["C" + item.id[1:]])


class ItemWrites(ListPageFixture):
    path: Path = Path()
    identity: str = ""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.path = self.root / "change-reviews/change-review - sdlc.md"
        self.path.parent.mkdir(exist_ok=True)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "NEXT_STATE_DIR": str(self.root / "next"),
                                                 "REVIEW_LINKS_ROOT": str(self.root / "reviews")}))
        item = self.add("Check the switch")
        self.identity = item.id
        first = row("C1", item, check=delivery_store.ENTRY_CHECK)
        first["Producer"] = MORTY.id
        text = table(first, {**row("C2", item, words="Stored only."), "Merged": "2026-11-14 · bbbbbb12"})
        _ = self.path.write_text(text)
        self.addCleanup(lambda: self.assertEqual(self.path.read_bytes(), text.encode()))
        history = change_move.read(KEY, self.path, item, review.review_routing((self.path,)).record)
        change_move.save(MORTY.id, item.id, history, MOMENT)
        list_settings.write_routes(records.folder(MORTY.id), {list_settings.Family.CHANGES: list_settings.Route.MOVED})

    def saved(self) -> records.ListItem:
        return records.load(MORTY.id, self.identity)

    def native(self, producer: str = OWNER.id) -> str:
        return item_changes.save(self.path, self.identity, "New switch.", {
            "check": delivery_store.ENTRY_CHECK, "producer": producer, "merge": "bcdef123" + "0" * 32,
            "listing": self.path.name, "live": "2026-12-21", "image": "", "production": "Studio",
            "from_record": True, "urgency": "", "request": "second"}, False)["#"]

    def test_edit(self) -> None:
        native = self.native()
        for number, key in (("C1", KEY), (native, native)):
            change = Visible("Switch | " + number, "Press it", "A green light.")
            _ = review.edit_row(self.path, number, change, MOMENT.date(), self.root)
            _ = review.mark_row(self.path, number, MOMENT, self.root)
            _ = review.set_row_kind(self.path, number, "Read only", self.root)
            result = item_changes.cells(self.saved(), key)
            self.assertEqual((result["Change"], result["How to check"], result["Kind"]),
                             (change.change, change.how(), "Read only"))
            self.assertTrue(result["Urgency"])
        snapshot = review.review_snapshot(self.path)
        self.assertEqual({r["#"] for r in snapshot.pending}, {"C1", native})
        self.assertEqual([r["#"] for r in snapshot.reviewed], ["C2"])

    def test_each_index_reads_only_changed_items(self) -> None:
        """One press makes many indexes. The full List was read from the files for each of them."""
        other = self.add("Check the other switch")
        first = item_changes.index()
        first.entries[self.path.name][KEY]["Change"] = "Words of one command."
        with patch.object(records, "read_item", wraps=records.read_item) as reads:
            second = item_changes.index()
            self.assertEqual(reads.call_count, 0)
            self.assertEqual(second.entries[self.path.name][KEY], item_changes.cells(self.saved(), KEY))
            reads.reset_mock()
            # A write of another process changes only the file.
            store = records.item_store(MORTY.id)
            saved = store.read(self.identity)
            path = store.path(self.identity)
            words = second.entries[self.path.name][KEY]["Change"]
            _ = path.write_text(path.read_text().replace(words, "Words of another process."))
            self.assertNotEqual(store.read(self.identity), saved)
            third = item_changes.index()
            self.assertEqual([call.args[1] for call in reads.call_args_list], [self.identity])
            self.assertEqual(third.entries[self.path.name][KEY]["Change"], "Words of another process.")
            store.path(other.id).unlink()
            self.assertEqual(item_changes.index().items.keys(), third.items.keys() - {other.id})

    def held_change(self, key: str) -> HeldChange:
        holder = item_changes.holder(key)
        return holder if isinstance(holder, item_changes.NoChangeHolder) else (
            holder.item.id, item_changes.cells(holder.item, key))

    def named_changes(self, *keys: str) -> tuple[list[HeldChange], set[str]]:
        """Give the changes that a page reads after a restart, and the items that it decodes. The full read must agree."""
        self.clear_list_memory()
        with patch.object(records, "read_item", wraps=records.read_item) as reads, item_changes.named(keys):
            found = [self.held_change(key) for key in keys]
            decoded = {cast(str, call.args[1]) for call in reads.call_args_list}
            rows = item_changes.selected_rows(self.path, [key if item_changes.native(key) else key.partition("/")[2] for key in keys])
        self.assertEqual(found, [self.held_change(key) for key in keys])
        self.assertEqual(rows, [row for row in item_changes.rows(self.path) if item_changes.row_key(self.path, row["#"]) in keys])
        return found, decoded

    def other_change(self, key: str) -> str:
        """Add an item that holds one more change."""
        other = self.add("Check the other switch")
        _ = item_changes.save(self.path, other.id, "Other switch.", {
            "check": delivery_store.ENTRY_CHECK, "producer": OWNER.id, "merge": "", "listing": self.path.name,
            "live": "2026-11-14", "image": "", "production": "Studio", "from_record": False, "urgency": "", "request": ""},
            False, key=key)
        return other.id

    def test_a_named_read_decodes_only_the_holders(self) -> None:
        native, other = self.native(), self.other_change("sdlc/C7")
        _ = self.add("Check no switch")
        for keys, holders in (((KEY, native), {self.identity}), ((KEY, "sdlc/C7"), {self.identity, other}),
                              ((KEY, "sdlc/C9"), {self.identity}), (("sdlc/C9",), set[str]())):
            with self.subTest(keys=keys):
                found, decoded = self.named_changes(*keys)
                self.assertEqual(decoded, holders)
                self.assertEqual(found.count(item_changes.NoChangeHolder.ABSENT), keys.count("sdlc/C9"))
        self.clear_list_memory()
        with item_changes.named((KEY,)):
            self.assertEqual(self.held_change("sdlc/C7"), (other, item_changes.cells(records.load(MORTY.id, other), "sdlc/C7")),
                             "A key without a name in the request is on another item.")

    def test_a_named_read_after_a_restart_shows_each_change_of_the_list(self) -> None:
        other = self.other_change("sdlc/C7")
        store = records.item_store(MORTY.id)
        path = store.path(self.identity)
        before = item_changes.cells(self.saved(), KEY)

        def edit() -> None:
            _ = path.write_text(path.read_text().replace(before["Change"], "Words of another process."))

        def move() -> None:
            review.save_item_link(self.path, "C1", other, self.root)

        def remove() -> None:
            store.path(other).unlink()

        def add() -> None:
            self.assertEqual(self.other_change("sdlc/C8"), added)

        words = "Words of another process."
        added = f"L{records.load(MORTY.id, other).number + 1}"
        for write, keys, expected in ((edit, (KEY,), [(self.identity, words)]), (move, (KEY,), [(other, words)]),
                                      (remove, (KEY, "sdlc/C7"), []), (add, ("sdlc/C8",), [(added, "Other switch.")])):
            with self.subTest(write=write.__name__):
                _ = the_list.after_links(MORTY.id)
                the_list.save_link_rows()
                write()
                found, decoded = self.named_changes(*keys)
                shown = [(change[0], change[1]["Change"]) for change in found if not isinstance(change, item_changes.NoChangeHolder)]
                self.assertEqual(shown, expected)
                self.assertEqual(decoded, {identity for identity, _ in expected})

    def test_a_named_read_without_good_saved_rows_gives_the_full_read(self) -> None:
        _ = self.other_change("sdlc/C7")
        _ = the_list.after_links(MORTY.id)
        the_list.save_link_rows()
        saved = self.root / "state/counts/list-links.json"
        complete = saved.read_text()
        expected, _ = self.named_changes(KEY, "sdlc/C7", "sdlc/C9")
        for damage, content in (("empty", ""), ("cut", complete[:len(complete) // 2]),
                                ("wrong keys", complete.replace(KEY, "sdlc/C9")), ("missing", None)):
            with self.subTest(damage=damage):
                if content is None:
                    saved.unlink()
                else:
                    _ = saved.write_text(content)
                self.assertEqual(self.named_changes(KEY, "sdlc/C7", "sdlc/C9")[0], expected)

    def test_a_named_read_gives_the_error_of_the_full_read(self) -> None:
        other = self.add("Check the other switch")
        path = records.item_store(MORTY.id).path(other.id)
        copy = records.item_store(OWNER.id).path(other.id)

        def damage() -> None:
            _ = path.write_text("---\nbad\n")

        def duplicate() -> None:
            copy.parent.mkdir(parents=True)
            _ = shutil.copyfile(path, copy)

        root = record_store.list_root()

        def make_root_unreadable() -> None:
            _ = root.rename(root.with_name("other-state"))
            _ = root.write_text("A file is not a folder.")

        def remove_the_link_target() -> None:
            root.unlink()
            root.symlink_to(root.with_name("missing"))

        errors = records.ListError, records.IncompleteListScan
        for write, words in ((duplicate, "exists in two List folders"), (damage, other.id),
                             (make_root_unreadable, "Not a directory"), (remove_the_link_target, "No such file")):
            with self.subTest(write=write.__name__):
                write()
                self.clear_list_memory()
                with redirect_stderr(StringIO()) as full_lines, self.assertRaisesRegex(errors, words) as full:
                    _ = item_changes.index()
                self.clear_list_memory()
                with (redirect_stderr(StringIO()) as named_lines, item_changes.named((KEY,)),
                      self.assertRaisesRegex(errors, words) as named):
                    _ = item_changes.holder(KEY)
                self.assertEqual(str(named.exception), str(full.exception))
                self.assertEqual(named_lines.getvalue(), full_lines.getvalue())

    def test_a_named_read_shows_a_write_after_its_row_check(self) -> None:
        other = self.add("Check the other switch").id
        next_folder = self.other_change("sdlc/C9")
        waiting = records.item_store(MORTY.id).path(next_folder).rename(self.root / "waiting.md")

        def move() -> str:
            review.save_item_link(self.path, "C1", other, self.root)
            return other

        def add() -> str:
            return self.other_change("sdlc/C8")

        def add_in_a_new_folder() -> str:
            path = records.item_store(OWNER.id).path(next_folder)
            path.parent.mkdir(parents=True)
            _ = waiting.rename(path)
            return next_folder

        for write, key in ((move, KEY), (add, "sdlc/C8"), (add_in_a_new_folder, "sdlc/C9")):
            with self.subTest(write=write.__name__):
                writes, holders = [write], list[str]()

                def write_first(**_: object) -> object:
                    if writes:
                        holders.append(Context().run(writes.pop()))
                    return cast(object, mock.DEFAULT)

                self.clear_list_memory()
                with (patch.object(records, "scan_list_records", wraps=records.scan_list_records, side_effect=write_first),
                      item_changes.named((KEY, key))):
                    found = self.held_change(key)
                self.assertEqual(found, self.held_change(key))
                self.assertEqual([] if isinstance(found, item_changes.NoChangeHolder) else [found[0]], holders)

    def test_a_named_read_finds_a_change_of_an_older_projection(self) -> None:
        """A projection before version 14 has no change keys. A named read must not show its change as absent."""
        self.assertFalse(the_list.refresh_list_projections().unindexed)
        expected = self.held_change(KEY)
        self.assertIsInstance(expected, tuple)
        version = the_list._LIST_PROJECTION_VERSION  # pyright: ignore[reportPrivateUsage]
        entry = the_list._projection_path(records.folder(MORTY.id), self.identity)  # pyright: ignore[reportPrivateUsage]
        current = cast(dict[str, object], json.loads(zlib.decompress(entry.read_bytes())))
        shown = {name: value for name, value in cast(dict[str, str], current["studio_fields"]).items() if name != "record_details"}
        self.assertIn("record_details", cast(dict[str, str], current["studio_fields"]))
        # Version 13 is the last one that can have no record_details.
        rows = {13: {**current, "version": 13, "studio_fields": shown}, 14: {**current, "version": 14}}

        def leave() -> None:
            """A page can read the List before the refresh."""

        def refresh() -> None:
            self.assertFalse(the_list.refresh_list_projections().unindexed)
            saved = cast(dict[str, object], json.loads(zlib.decompress(entry.read_bytes())))
            self.assertEqual(saved["version"], version)

        for (older, saved_row), prepare in product(rows.items(), (leave, refresh)):
            with self.subTest(older=older, prepare=prepare.__name__):
                _ = entry.write_bytes(zlib.compress(json.dumps(saved_row).encode()))
                self.clear_list_memory()
                (self.root / "state/counts/list-links.json").unlink(missing_ok=True)
                prepare()
                self.assertEqual(self.named_changes(KEY)[0], [expected])

    def words(self) -> str:
        return item_changes.index().entries[self.path.name][KEY]["Change"]

    def test_index_shows_a_restored_file_with_the_old_time_and_size(self) -> None:
        path = records.item_store(MORTY.id).path(self.identity)
        text, state, words = path.read_text(), path.stat(), self.words()
        other = words.swapcase()
        self.assertNotEqual(words, other)
        for way in ("same file", "new file"):
            with self.subTest(way):
                self.assertEqual(self.words(), words)
                target = path if way == "same file" else self.root / "restored.md"
                _ = target.write_text(text.replace(words, other))
                os.utime(target, ns=(state.st_atime_ns, state.st_mtime_ns))
                _ = target.replace(path)
                self.assertEqual((path.stat().st_size, path.stat().st_mtime_ns), (state.st_size, state.st_mtime_ns))
                self.assertEqual(self.words(), other)
                _ = path.write_text(text)

    def test_index_shows_the_new_folder_of_an_item(self) -> None:
        path = records.item_store(MORTY.id).path(self.identity)
        self.assertEqual(item_changes.index().items[self.identity].keeper, MORTY.id)
        target = records.item_store(OWNER.id).path(self.identity)
        target.parent.mkdir(parents=True, exist_ok=True)
        _ = path.rename(target)
        self.assertEqual(item_changes.index().items[self.identity].keeper, OWNER.id)

    def test_index_reads_the_copy_during_a_list_stop(self) -> None:
        path = records.item_store(MORTY.id).path(self.identity)
        root = self.root / "state"
        text, words = path.read_text(), self.words()
        with TemporaryDirectory() as folder:
            copy = Path(shutil.copytree(root, Path(folder) / "copy"))
            _ = (copy / path.relative_to(root)).write_text(text.replace(words, "Words of the copy."))
            release = record_store.show_lists_from(lambda: record_store.ListView(backup=copy))
            self.addCleanup(release)
            self.assertEqual(self.words(), "Words of the copy.")
            _ = path.write_text(text.replace(words, "Words of the stop."))
            self.assertEqual(self.words(), "Words of the copy.")
            release()
            self.assertEqual(self.words(), "Words of the stop.")

    def test_a_press_reads_the_list_again_after_another_writer(self) -> None:
        @item_changes.press
        def press() -> None:
            first = item_changes.index()
            self.assertIs(item_changes.index(), first)
            store = records.item_store(MORTY.id)
            with store.locked():
                the_list.save_item(store, item_changes.route_change(self.saved(), KEY, OWNER.id))
            second = item_changes.index()
            self.assertEqual(second.items[self.identity].item, self.saved())
            self.assertNotEqual(first.items[self.identity].item, self.saved())
            # A change writer puts its own write in the index.
            item_changes.edit_change(self.path, "C1", lambda item, key: item_changes.route_change(item, key, MORTY.id))
            self.assertIs(item_changes.index(), second)
            self.assertEqual(second.items[self.identity].item, self.saved())

        press()

    def test_each_direct_write_of_an_item_file_is_counted(self) -> None:
        """A press reads the List again only when the count is different."""
        store = records.item_store(MORTY.id)

        def file_change(title: str) -> None:
            _ = the_list.add_change_item(title, owner=OWNER.id, review_key=KEY, source="test")

        def replace_file() -> None:
            the_list.publish_list_replacements((store.path(self.identity),))

        def fail_after_the_move() -> None:
            with patch.object(the_list, "_save", side_effect=ValueError("stop")), self.assertRaisesRegex(ValueError, "stop"):
                file_change("Fail to file the change")

        def restore() -> None:
            with self.assertRaisesRegex(ValueError, "stop"), the_list.rollback_published_changes():
                with store.locked():
                    the_list.save_item(store, replace(self.saved(), reviews=(*self.saved().reviews, "sdlc/C2")))
                raise ValueError("stop")

        def remove() -> None:
            with self.assertRaisesRegex(ValueError, "stop"), the_list.rollback_published_changes():
                _ = the_list.add_change_item("File another change", owner=OWNER.id, review_key="sdlc/C9", source="test")
                raise ValueError("stop")

        saved = self.saved()
        # The failed save writes the first item, then restores the first item and the target.
        for case, write, count in (("replacement", replace_file, 1), ("restored item", restore, 2), ("removed item", remove, 2),
                                   ("failed save", fail_after_the_move, 3)):
            with self.subTest(case):
                before = record_store.item_writes()
                write()
                self.assertEqual(record_store.item_writes() - before, count)
                self.assertEqual(self.saved(), saved)
        before = record_store.item_writes()
        file_change("File the change")
        self.assertEqual(record_store.item_writes() - before, 2)
        self.assertNotIn(KEY, self.saved().reviews)

    def test_a_restore_after_a_failed_sequence_unlink_is_counted(self) -> None:
        other = the_list.add(MORTY.id, "Check the other switch", owner=OWNER.id, source="nate", changes={
            "blocked_by": (records.ItemDependency(self.saved().number, records.AFTER_CONDITION),)})
        links, _ = the_list.folder_sequence_links(MORTY.id)
        words = json.dumps([other.number, [link.fields() for link in links.group(other.number)]])
        request = records.PageRequest("unlink", "sequence-unlink", words)
        write = record_store.NumberedRecords.write
        saved: list[str] = []

        def fail_after_the_write(store: record_store.NumberedRecords, identity: str, fields: dict[str, str], body: str) -> None:
            write(store, identity, fields, body)
            saved.append(identity)
            raise OSError("The write failed.")

        before = record_store.item_writes()
        with (patch.object(record_store.NumberedRecords, "write", autospec=True, side_effect=fail_after_the_write),
              self.assertRaisesRegex(OSError, "The write failed")):
            _ = the_list.save_sequence_unlink(MORTY.id, self.identity, request)
        # The write counts one time, and its restore counts one time.
        self.assertEqual((saved, record_store.item_writes() - before), ([other.id], 2))
        self.assertEqual(records.load(MORTY.id, other.id), other)

    def test_a_removed_item_is_not_listed(self) -> None:
        """Another thread can remove the item between the two reads of a press."""
        records.item_store(MORTY.id).path(self.identity).unlink()
        with self.assertRaises(review.RowNotListed), item_changes.locked_items((self.identity,)):
            self.fail("The item is not on the List.")

    def test_a_new_user_zone_reads_each_kept_item_again(self) -> None:
        _ = self.add("Check the other switch")
        items = item_changes.index().items
        with patch.object(records, "read_item", wraps=records.read_item) as reads:
            with patch.object(records, "kept_zone", return_value=ZoneInfo("Pacific/Auckland")):
                for expected in (len(items), 0):
                    self.assertEqual(item_changes.index().items.keys(), items.keys())
                    self.assertEqual(reads.call_count, expected)
                    reads.reset_mock()
            self.assertEqual(item_changes.index().items, items)
            self.assertEqual(reads.call_count, len(items))

    def test_a_deleted_item_leaves_the_memory(self) -> None:
        other = self.add("Check the other switch")
        kept = weakref.ref(item_changes.index().items[other.id].item)
        self.assertIsNotNone(kept())
        records.item_store(MORTY.id).path(other.id).unlink()
        _ = item_changes.index()
        _ = gc.collect()
        self.assertIsNone(kept())

    def test_indexes_of_two_threads_share_one_read(self) -> None:
        _ = self.native()
        expected = item_changes.index()
        path = records.item_store(MORTY.id).path(self.identity)
        # The new state of the file makes each index read the item again.
        path.touch()
        start = Barrier(2)

        def read(_: int) -> item_changes.Index:
            _ = start.wait(10)
            return item_changes.index()

        with patch.object(records, "read_item", wraps=records.read_item) as reads, ThreadPoolExecutor(2) as pool:
            for index in pool.map(read, range(2)):
                self.assertEqual((index.items, index.entries, index.holders), (expected.items, expected.entries, expected.holders))
        self.assertEqual(reads.call_count, 1)

    def test_index_shows_a_write_of_its_own_process(self) -> None:
        before = item_changes.index()
        review.record_review_log(self.path, "C1", REPLY.words, self.root, REPLY.who,
                                 feedback_request_id=REPLY.feedback_request_id, event_time=REPLY.time)
        after = item_changes.index()
        self.assertEqual(after.items[self.identity].item, self.saved())
        self.assertEqual(after.entries[self.path.name][KEY], item_changes.cells(self.saved(), KEY))
        self.assertNotEqual(after.entries[self.path.name][KEY], before.entries[self.path.name][KEY])
        self.assertNotIn(REPLY.words, before.entries[self.path.name][KEY]["Review log"])

    def test_events(self) -> None:
        store = records.item_store(MORTY.id)
        fields, body = store.read(self.identity)
        body = body.replace('- {"time":', '- { "time":', 1)
        store.write(self.identity, fields, body)
        review.record_review_log(self.path, "C1", REPLY.words, self.root, REPLY.who,
                                 feedback_request_id=REPLY.feedback_request_id, event_time=REPLY.time)
        for _ in range(2):
            review.record_review_log(self.path, "C1", "feedback: Try again.\nUse blue.", self.root,
                                     feedback_request_id=SLOT, event_time=ASK.time, before=REPLY)
        saved = self.saved()
        self.assertEqual(saved.record_details[KEY].get("feedback_ids"), [SLOT])
        events = review_events.decode(item_changes.cells(saved, KEY)["Review log"])
        self.assertEqual([event.words for event in events], ["feedback: Try again.\nUse blue.", REPLY.words])
        self.assertTrue(store.read(self.identity).body.startswith(body.rstrip()))

    def test_withdraw(self) -> None:
        native = self.native()
        self.assertEqual(review.remove_changes("bcdef123" + "0" * 32, self.root), [native])
        self.assertEqual(item_changes.cells(self.saved(), native)["Verdict"], review.WITHDRAWN)
        self.assertIn(native, self.saved().reviews)
        self.assertTrue(review.withdraw_row(self.path, "C1", "Wrong switch.", MOMENT, self.root))
        review.correct_withdraw_who(self.path, "C1", MOMENT.isoformat(), OWNER.name, self.root)
        review.reopen_row(self.path, "C1", "Try again.", MOMENT, self.root)
        result = item_changes.cells(self.saved(), KEY)
        self.assertNotIn("Verdict", result)
        events = review_events.decode(result["Review log"])
        self.assertEqual((events[0].who, events[-1].words), (OWNER.name, "Reopened: Try again."))

    def test_link_moves_the_full_record(self) -> None:
        """The key moved without its record, and a native key stayed on both items."""
        native = self.native()
        hana = item_changes.save(self.path.with_name("change-review - hana.md"), self.identity, "Old switch.", {
            "check": delivery_store.ENTRY_CHECK, "producer": OWNER.id, "merge": "", "listing": "change-review - hana.md",
            "live": "2026-11-14", "image": "", "production": "Studio", "from_record": False, "urgency": "",
            "request": ""}, False, key="hana/D1")
        self.assertEqual(hana["#"], "D1")
        review.record_review_log(self.path, native, ASK.words, self.root, feedback_request_id=SLOT)
        target = self.add("Check the other switch")
        self.enterContext(patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": MORTY.current_session}))
        for key in (KEY, native, "hana/D1"):
            with self.subTest(key):
                before = item_changes.cells(self.saved(), key)
                arguments = ["link", target.id, "--review-key", key, "--source", "morty"]
                self.assertEqual(the_list.main(arguments), 0)
                source, after = self.saved(), records.load(MORTY.id, target.id)
                self.assertNotIn(key, source.reviews)
                self.assertEqual(item_changes.cells(source, key), {})
                self.assertEqual(item_changes.cells(after, key), {**before, "Item": target.id})
                self.assertEqual(item_changes.index().holders[key], target.id)
                self.assertEqual(the_list.main(arguments), 0)
                self.assertEqual((self.saved(), records.load(MORTY.id, target.id)), (source, after))

    def test_link_finishes_an_interrupted_transfer(self) -> None:
        native, target = self.native(), self.add("Check the other switch")
        self.enterContext(patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": MORTY.current_session}))
        arguments = ["link", target.id, "--review-key", KEY, "--review-key", native, "--source", "morty"]
        save = the_list.save_change_text

        def stop_at_source(store: record_store.NumberedRecords, item: records.ListItem, text: record_store.RecordText) -> None:
            if item.id == self.identity:
                raise InterruptedError
            save(store, item, text)

        with patch.object(the_list, "save_change_text", stop_at_source):
            self.assertEqual(the_list.main(arguments), 1)
        self.assertIn(KEY, self.saved().record_details)
        self.assertIn(KEY, records.load(MORTY.id, target.id).record_details)
        self.assertEqual(the_list.main(arguments), 0)
        after = records.load(MORTY.id, target.id)
        for key in (KEY, native):
            self.assertEqual(item_changes.cells(self.saved(), key), {})
            self.assertNotIn(key, self.saved().reviews)
            self.assertEqual(item_changes.cells(after, key)["Item"], target.id)

    def test_transfer(self) -> None:
        native = self.native()
        target = self.add("Check the other switch")
        review.record_review_log(self.path, "C1", ASK.words, self.root, feedback_request_id=SLOT)
        def add_exchange(item: records.ListItem, key: str) -> records.ListItem:
            cells = item_changes.cells(item, key)
            pairs = change_move.exchanges(key, self.path, cells, {}, (ASK,), item, review.review_routing((self.path,)).record)
            return change_move.conversation(item, pairs)

        item_changes.edit_change(self.path, "C1", add_exchange)
        validation = records.ListReport(records.ReportKind.VALIDATION, KEY, "Check again.")
        item_changes.edit_change(self.path, "C1", lambda item, key: records.with_report(item, validation))
        attempt = "list-fault"
        review.record_review_log(self.path, "C1", "not works: Still red.", self.root,
                                 feedback_request_id=review.LIST_VERDICT_MARK + attempt)
        the_list.apply_linked_change_fault(MORTY.id, self.identity, KEY, attempt, "Still red.")
        before = self.saved()
        review.save_item_link(self.path, "C1", target.id, self.root)
        after = records.load(MORTY.id, target.id)
        self.assertEqual(after.filed_exchanges, before.filed_exchanges)
        self.assertEqual(after.conversation, before.conversation)
        self.assertEqual(self.saved().filed_exchanges, ())
        self.assertEqual(item_changes.cells(self.saved(), KEY), {})
        self.assertEqual(item_changes.cells(self.saved(), native)["Item"], self.identity)
        moved = item_changes.cells(records.load(MORTY.id, target.id), KEY)
        self.assertEqual((moved["Item"], review_events.decode(moved["Review log"])[0].words), (target.id, ASK.words))

        self.assertIn(validation, records.item_reports(after))
        self.assertNotIn(validation, records.item_reports(self.saved()))
        the_list.apply_linked_change_fault(MORTY.id, target.id, KEY, attempt, "Still red.")
        self.assertEqual(records.load(MORTY.id, target.id), after)
        expected = self.saved(), after
        store = records.item_store(MORTY.id)
        with store.locked():
            the_list.save_item(store, before)
            the_list.save_item(store, target)
        self.stop_transfer(self.identity, target.id)
        self.assertEqual((self.saved(), records.load(MORTY.id, target.id)), (before, after))
        self.assertEqual(item_changes.index().holders[KEY], target.id)
        self.assertEqual(the_list.review_fallback_destination(KEY), the_list.moved_report_candidate(MORTY.id, KEY))
        self.assertEqual(item_changes.index().entries[self.path.name][KEY]["Item"], target.id)
        Context().run(review.save_item_link, self.path, "C1", target.id, self.root)
        self.assertEqual((self.saved(), records.load(MORTY.id, target.id)), expected)

    def stop_transfer(self, source: str, destination: str) -> None:
        save = the_list.save_change_text

        def stop_at_source(store: record_store.NumberedRecords, item: records.ListItem, text: record_store.RecordText) -> None:
            if item.id == source:
                raise InterruptedError
            save(store, item, text)

        with patch.object(the_list, "save_change_text", stop_at_source), self.assertRaises(InterruptedError):
            review.save_item_link(self.path, "C1", destination, self.root)

    def test_transfer_after_reply(self) -> None:
        source = self.add("Check the newer switch")
        review.save_item_link(self.path, "C1", source.id, self.root)

        question = {"question_id": SLOT, "text": QUESTION}

        def file_exchange(item: records.ListItem, key: str) -> records.ListItem:
            cells = item_changes.cells(item, key)
            events = review_events.decode(cells["Review log"])
            pairs = change_move.exchanges(key, self.path, cells, {"question": question}, events, item,
                                          review.review_routing((self.path,)).record)
            return change_move.conversation(item, pairs)

        review.record_review_log(self.path, "C1", ASK.words, self.root, feedback_request_id=SLOT, event_time=ASK.time)
        item_changes.edit_change(self.path, "C1", file_exchange)
        self.stop_transfer(source.id, self.identity)
        self.assertEqual(item_changes.index().holders[KEY], source.id)
        review.record_review_log(self.path, "C1", REPLY.words, self.root, REPLY.who,
                                 feedback_request_id=REPLY.feedback_request_id, event_time=REPLY.time)
        question["answer"] = ANSWER
        item_changes.edit_change(self.path, "C1", file_exchange)
        with patch.object(review, "end_row_scratch", return_value=[]):
            result = review.save_verdict(self.path, "C1", "works", self.root)
        self.assertIsInstance(result, review.VerdictSaved)
        holder = records.load(MORTY.id, source.id)
        for _ in range(2):
            Context().run(review.save_item_link, self.path, "C1", self.identity, self.root)
            saved = self.saved()
            cells = item_changes.cells(saved, KEY)
            self.assertEqual(cells["Verdict"], "works")
            self.assertEqual([event.words for event in review_events.decode(cells["Review log"])],
                             [ASK.words, REPLY.words, "works"])
            self.assertEqual(saved.filed_exchanges, holder.filed_exchanges)
            self.assertEqual(len(saved.filed_exchanges), 1)
            self.assertEqual(saved.conversation, holder.conversation)
            assert saved.conversation
            self.assertEqual([message.words for message in saved.conversation.messages], [QUESTION, ANSWER])
            self.assertEqual(records.load(MORTY.id, source.id), source)

    def test_transfer_to_question(self) -> None:
        list_settings.write_model(records.folder(MORTY.id), list_settings.Model.NEW)
        question = self.answered_list_question()
        store = records.item_store(MORTY.id)
        with store.locked():
            the_list.save_item(store, replace(question, item_type=records.NoItemType.ABSENT))
        review.save_item_link(self.path, "C1", question.id, self.root)
        saved = records.load(MORTY.id, question.id)
        self.assertEqual((records.item_type(saved), saved.state), (records.ItemType.QUESTION, records.ItemState.ANSWERED))
        self.assertEqual(saved.filed_exchanges, question.filed_exchanges)

    @item_changes.session
    def test_stale_holder(self) -> None:
        other = self.add("Second switch")
        self.assertEqual(item_changes.index().holders[KEY], self.identity)
        Context().run(item_changes.transfer, self.path, "C1", other.id)
        _ = review.set_row_kind(self.path, "C1", "Read only", self.root)
        self.assertEqual(item_changes.cells(records.load(MORTY.id, other.id), KEY)["Kind"], "Read only")
        Context().run(item_changes.transfer, self.path, "C1", self.identity)
        item_changes.transfer(self.path, "C1", other.id)
        self.assertNotIn(KEY, self.saved().record_details)
        self.assertEqual(item_changes.cells(records.load(MORTY.id, other.id), KEY)["Item"], other.id)

    def test_batch(self) -> None:
        native = self.native()
        file = self.root / "batch.json"
        _ = file.write_text(json.dumps([{"op": "verdict", "production": "Studio", "row": number,
                                         "list": str(self.path), "verdict": "works"} for number in ("C1", native)]))
        with patch.object(review, "production_doc", return_value=self.root), patch.object(review, "end_row_scratch", return_value=[]):
            _ = review.batch(file)
        for key in (KEY, native):
            result = item_changes.cells(self.saved(), key)
            self.assertEqual(result["Verdict"], "works")
            self.assertEqual(review_events.decode(result["Review log"])[-1].words, "works")

    def test_producer(self) -> None:
        plan = review.move_producer(MORTY.id, OWNER.id, write=False)
        self.assertEqual(item_changes.cells(self.saved(), KEY)["Producer"], MORTY.id)
        self.assertEqual(review.move_producer(MORTY.id, OWNER.id, write=True), plan)
        self.assertEqual(item_changes.cells(self.saved(), KEY)["Producer"], OWNER.id)
        self.assertEqual(self.saved().record_details[KEY].get("producer"), MORTY.id)
        self.assertEqual(self.saved().record_details[KEY].get("routing_producer"), OWNER.id)
        self.assertEqual(old_changes.write_rows(self.path, [], self.root, MOMENT.date()), [])
        self.assertEqual(old_changes.link_rows("sdlc", [{"#": "C2", "Item": self.identity}]), 0)
        self.assertNotIn("sdlc/C2", self.saved().reviews)

    def test_take_back_old(self) -> None:
        self.assertIn((self.identity, "abcdef12"), review.entry_keys())
        self.assertEqual(review.remove_changes("abcdef12" + "0" * 32, self.root), [KEY])
        result = item_changes.cells(self.saved(), KEY)
        self.assertEqual((result["Verdict"], result["Item"]), (review.WITHDRAWN, self.identity))
        self.assertEqual(review.entry_keys(), {(self.identity, "bbbbbb12")})

    def test_entry_keys_after_a_person_withdrew_the_rows(self) -> None:
        for number, reason in (("C1", "Wrong item"), (self.native(), r"Wrong \| item <br> here")):
            self.assertTrue(review.withdraw_row(self.path, number, reason, MOMENT, self.root))
        self.assertEqual(review.entry_keys(), {(self.identity, merge) for merge in ("abcdef12", "bbbbbb12", "bcdef123")})

    def test_take_back_batch(self) -> None:
        native = self.native()
        review.record_review_log(self.path, native, REPLY.words, self.root, REPLY.who,
                                 feedback_request_id=REPLY.feedback_request_id, event_time=REPLY.time)
        before = self.saved()
        merges = ["bcdef123" + "0" * 32, "abcdef12" + "0" * 32]
        with (patch.object(delivery_store, "records_for_merge", return_value=[True]),
              patch.object(the_list, "change_item_records", wraps=the_list.change_item_records) as scans):
            lines = review.take_back_changes(merges, self.root)
        self.assertEqual(scans.call_count, 1)
        self.assertEqual(len(lines), 2)
        saved = self.saved()
        self.assertIn(native, saved.reviews)
        self.assertEqual(records.item_reports(saved), records.item_reports(before))
        self.assertEqual(saved.record_details[native].get("merge"), merges[0])
        result = item_changes.cells(saved, native)
        self.assertEqual(result["Verdict"], review.WITHDRAWN)
        self.assertEqual(review_events.decode(result["Review log"])[0], REPLY)
        self.assertEqual(item_changes.cells(saved, KEY)["Verdict"], review.WITHDRAWN)

    def test_take_back_without_review_folder(self) -> None:
        native = self.native()
        merge = "bcdef123" + "0" * 32
        with (patch.dict(os.environ, {"REVIEW_LINKS_ROOT": str(self.root / "missing" / "reviews")}),
              patch.object(delivery_store, "records_for_merge", return_value=[True])):
            line, = review.take_back_changes([merge], self.root)
        self.assertIn("took back " + native, line)
        self.assertEqual(item_changes.cells(self.saved(), native)["Verdict"], review.WITHDRAWN)

    @contextmanager
    def concurrent_save[T](self, save: Callable[[], T], ready: Event, resume: Event) -> Generator[Future[T]]:
        """Release the worker even if the second save fails before it requests the lock."""
        with ThreadPoolExecutor(1) as worker:
            result = worker.submit(Context().run, save)
            result.add_done_callback(lambda _: ready.set())
            try:
                self.assertTrue(ready.wait(TEST_HANG_GUARD_SECS))
                if result.done():
                    _ = result.result()
                    self.fail("The first save missed the lock.")
                yield result
            finally:
                resume.set()
            _ = result.result(TEST_HANG_GUARD_SECS)

    def test_take_back_during_registration(self) -> None:
        native = self.native()
        merge = "bcdef123" + "0" * 32
        image_lock = review.image_reference_lock
        registering, withdrawing = Event(), Event()
        caller = current_thread()

        @contextmanager
        def images() -> Generator[None]:
            if current_thread() is caller:
                if not withdrawing.is_set():
                    withdrawing.set()
                    self.assertFalse(record_store.holds_list_lock())
                with image_lock():
                    yield
            else:
                with image_lock():
                    registering.set()
                    self.assertTrue(withdrawing.wait(TEST_HANG_GUARD_SECS))
                    yield

        def register() -> list[str]:
            shot = self.root / "light.png"
            _ = shot.write_bytes(b"light")
            change = Visible("New light", "Press it", "A green light.", image=image_store.register_change(shot))
            return review.append_rows(self.path, [change], MOMENT.date(), "", self.root, producers=[MORTY.id],
                                      record=staff.snapshot(), bind_items=True)

        with (patch.object(review, "image_reference_lock", images),
              patch.object(delivery_store, "records_for_merge", return_value=[True]),
              self.concurrent_save(register, registering, withdrawing)):
            line, = Context().run(review.take_back_changes, [merge], self.root)
        self.assertIn("took back " + native, line)
        self.assertEqual(item_changes.cells(self.saved(), native)["Verdict"], review.WITHDRAWN)
        self.assertIn("New light", [row["Change"] for row in review.pending(self.path)])

    def linked_proposal(self, extra: str = "") -> tuple[Path, str]:
        path = record_store.state_root() / OWNER.id / "proposals/P1.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(f"---\nproposal_id: P1\nproduction_id: {OWNER.id}\nproposed_by: {OWNER.id}\n"
                            + "tags: [issue, proposal]\nstatus: open\nstage: backlog\nreview_state: waiting\n"
                            + f"waiting_why: Which switch?\n{extra}---\n\nUse the blue switch.\n")
        item = self.add("Switch", records.ItemState.NEW, item_type=records.ItemType.PROPOSAL)
        self.identity = item.id
        key = f"proposal/{path}"
        linked = the_list.link(MORTY.id, item.id, (key,), source="nate")
        source: proposal_move.ProposalSource = {"key": key, "path": str(path), "digest": proposal_move.digest(key, path),
                                                "group": "title only"}
        proposal_move.save(MORTY.id, item.id, proposal_move.read(source, linked))
        list_settings.write_routes(records.folder(MORTY.id), {list_settings.Family.PROPOSALS: list_settings.Route.MOVED})
        return path, self.native()

    def close_during_save[T](self, path: Path, native: str, save: Callable[[], T], *, later: bool) -> T:
        caller = current_thread()
        saved, closing = Event(), Event()
        target = (review_later.path().with_suffix(".lock") if later else
                  change_routing.review_root().resolve() / ".review-link-delivery.lock")
        exclusive = file_lock.exclusive
        held: list[file_lock.LockAvailability] = []

        @contextmanager
        def overlap(lock: Path, *, wait: bool = True) -> Generator[file_lock.LockResult]:
            if lock == target and current_thread() is caller:
                issue, = (self.root / ".local/state/proposal-issue/locks").glob("*.lock")
                held.append(file_lock.probe_existing_exclusive(issue))
                closing.set()
            with exclusive(lock, wait=wait) as result:
                yield result
                if lock == target and current_thread() is not caller:
                    # The page refuses an answer after the close. Keep its lock after the answer saves.
                    saved.set()
                    self.assertTrue(closing.wait(TEST_HANG_GUARD_SECS))

        with (patch.object(file_lock, "exclusive", overlap),
              patch.object(change_routing.StaffRouting, "production", return_value=self.root),
              patch.object(review, "end_row_scratch", return_value=[]),
              self.concurrent_save(save, saved, closing) as result):
            _ = Context().run(proposal_issue.edit, path, {"status": "closed"}, MOMENT.date())
        self.assertEqual(held, [file_lock.LockAvailability.AVAILABLE])
        self.assertIs(self.saved().state, records.ItemState.CLOSED)
        self.assertEqual(item_changes.cells(self.saved(), native)["Verdict"], "works")
        return result.result()

    def test_proposal_close_during_answer(self) -> None:
        path, native = self.linked_proposal()
        item = review_items.issue_item(proposal_issue.read_proposal(path), OWNER.id, staff.snapshot(),
                                       zone=ZoneInfo("America/New_York"))
        status = change_page.DeliveryStatus(change_routing.review_root())
        answer = decision_store.prepare_answer(item, OWNER.name)

        def reply() -> bool:
            with status.locked():
                return answer("Use blue.")

        self.assertTrue(self.close_during_save(path, native, reply, later=False))
        self.assertEqual(proposal_issue.review_log(proposal_issue.read_proposal(path))[-1].words, "Answer: Use blue.")

    def test_proposal_close_during_proof_move(self) -> None:
        token = "r" + "b" * 42
        submission: dict[str, object] = {"request_id": "request-1", "request_digest": "a" * 64, "evidence": {"kind": "none"},
                                       "images": [], "reply_token": token}
        path, native = self.linked_proposal(f"review_submission: {json.dumps(submission)}\n")
        _ = self.open_check(native)
        review_later.save(native, datetime.fromisoformat("2099-01-01T00:00:00-05:00"))

        def move() -> tuple[int, int]:
            return review_submissions.move_reply_proofs(staff.snapshot(), dry_run=False)

        self.assertEqual(self.close_during_save(path, native, move, later=True), (1, 1))
        issue = proposal_issue.read_proposal(path)
        self.assertNotIn("reply_token", issue.value("review_submission"))
        details = cast(new_records.ProposalDetails, self.saved().record_details[f"proposal/{path}"])
        assert "review_submission" in details
        self.assertNotIn("reply_token", details["review_submission"])
        origin = proposal_issue.review_submission(issue)
        assert isinstance(origin, new_item_dialog.ReviewSubmission)
        self.assertTrue(new_item_dialog.matches_reply_reference(origin, token))
        self.assertEqual(reply_proofs.read(origin.proof_identity(path.stem)).reply, origin.reply_proof)
        self.assertNotIn(native, review_later.times())

    def test_refusal_close_during_question_transfer(self) -> None:
        folder = records.folder(MORTY.id)
        list_settings.write_model(folder, list_settings.Model.NEW)
        list_settings.write_routes(folder, {list_settings.Family.QUESTIONS: list_settings.Route.MOVED})
        doc = self.root / "sdlc.md"
        _ = doc.write_text("> **Status: PRODUCTION — running.**\n- **Merge branch:** main\n")
        owner = replace(OWNER, doc=staff.LiveDoc(local_machine(), doc))
        members = staff.StaffSnapshot((MORTY, DWIGHT, owner))
        _ = staff.record_path().write_text(members.encode())
        sent = review_submissions.submit(new_item_dialog.NewItemRequest(
            f"r1-{1:032x}-question-{MORTY.id}", new_item_dialog.SubmissionKind.QUESTION, MORTY.id,
            "Which layout should I use?", new_item_dialog.NoEvidence()))
        refusal = update_registration.QuestionRecord(the_list.allocate_question(DWIGHT.id, members), owner.id, DWIGHT.id,
            update_registration.OutstandingItem(since=MOMENT.strftime("%Y-%m-%dT%H:%M"), text="The unit needs approval.",
                asked_by=DWIGHT.id, question="May the unit continue?", permission_refusals=["fixture"], review_id="Q2"), "open")
        answer_sources.create_question(refusal, members)
        first = records.load_question_item(refusal.path)
        follower = the_list.make_work_item(MORTY.id, registered_question().path.stem, the_list.WorkItemKind.TASK,
                                           source=records.PAGE_SOURCE, assignment=the_list.TaskAssignment(OWNER.id, "switch"))
        _ = the_list.wait_after(MORTY.id, follower.id, (first.number,), "", source=OWNER.name)
        earlier = update_registration.outstanding_path_for_owner(MORTY.id)
        later = update_registration.outstanding_path_for_owner(owner.id)
        caller = current_thread()
        wrapping, starting = Event(), Event()
        lock = update_registration.outstanding_lock
        held: list[file_lock.LockAvailability] = []

        @contextmanager
        def owners(path: Path, *, existing_only: bool = False, wait: bool = True) -> Generator[None]:
            if current_thread() is caller and path == earlier and not starting.is_set():
                held.append(file_lock.probe_existing_exclusive(later.with_suffix(".lock")))
                starting.set()
                self.assertEqual(held, [file_lock.LockAvailability.AVAILABLE])
            if current_thread() is not caller and path == later:
                wrapping.set()
                self.assertTrue(starting.wait(TEST_HANG_GUARD_SECS))
            with lock(path, existing_only=existing_only, wait=wait):
                yield

        def wrap() -> None:
            tidy_wrapped.keep_open_review_items(owner, (MORTY.id,), None, update_registration.QuestionStaff.for_record(members))

        with (patch.object(update_registration, "outstanding_lock", owners),
              patch.object(the_list, "_send_assignment_notice", return_value=the_list.AssignmentDelivery.ACCEPTED) as notice,
              self.concurrent_save(wrap, wrapping, starting)):
            _ = Context().run(the_list.close, MORTY.id, first.id, "Stopped in Studio.", source=records.PAGE_SOURCE)
        self.assertEqual(held, [file_lock.LockAvailability.AVAILABLE])
        self.assertIs(records.load_question_item(refusal.path).state, records.ItemState.CLOSED)
        self.assertIs(records.load(MORTY.id, follower.id).state, records.ItemState.WORKING)
        self.assertEqual(update_registration.read_review_question(sent.path).owner, owner.id)
        notice.assert_called_once()

    def test_take_back_during_a_press(self) -> None:
        native = self.native()
        merge = "bcdef123" + "0" * 32
        delivery_lock = review.review_delivery_lock
        withdrawal_at_delivery = Event()

        @contextmanager
        def withdrawal_lock(root: Path) -> Generator[file_lock.LockResult]:
            if not withdrawal_at_delivery.is_set():
                withdrawal_at_delivery.set()
                self.assertFalse(record_store.holds_list_lock())
            with delivery_lock(root) as result:
                yield result

        with (patch.object(delivery_store, "records_for_merge", return_value=[True]),
              patch.object(review, "review_delivery_lock", withdrawal_lock), ThreadPoolExecutor(1) as worker):
            with delivery_lock(change_routing.review_root()):
                result = worker.submit(Context().run, review.take_back_changes, [merge], self.root)
                self.assertTrue(withdrawal_at_delivery.wait(TEST_HANG_GUARD_SECS))
                with record_store.list_destination_lock():
                    pass
            line, = result.result(TEST_HANG_GUARD_SECS)
        self.assertIn("took back " + native, line)
        self.assertEqual(item_changes.cells(self.saved(), native)["Verdict"], review.WITHDRAWN)

    def test_take_back_with_verdict(self) -> None:
        native = self.native()
        merge = "bcdef123" + "0" * 32
        path = change_routing.delivery_path(self.root / "reviews", self.path, native)
        pending = {"verdict": {"state": "pending", "attempt": SLOT, "recipients": [OWNER.id]}}
        _ = path.write_text(json.dumps(pending))
        before = self.saved()
        with patch.object(delivery_store, "records_for_merge", return_value=[True]):
            lines = review.take_back_changes([merge], self.root)
        self.assertIn("pending verdict message", lines[0])
        self.assertEqual(self.saved(), before)
        self.assertEqual(json.loads(path.read_bytes()), pending)
        path.unlink()
        with patch.object(review, "end_row_scratch", return_value=[]):
            _ = review.save_verdict(self.path, native, "works", self.root)
        before = self.saved()
        self.assertEqual(review.remove_changes(merge, self.root), [])
        self.assertEqual(self.saved(), before)

    def test_take_back_with_a_fault_on_the_item(self) -> None:
        native = self.native()
        # The words of nate are in the log. The change itself has no verdict, so it is still open.
        review.record_review_log(self.path, native, "Check found a problem: No light.", self.root, "nate")
        cells = item_changes.cells(self.saved(), native)
        self.assertFalse(cells.get("Verdict"))
        self.assertIs(review.current_verdict(cells).kind, review.ChangeVerdictKind.NOT_WORKS)
        self.assertEqual(review.remove_changes("bcdef123" + "0" * 32, self.root), [native])
        self.assertEqual(item_changes.cells(self.saved(), native)["Verdict"], review.WITHDRAWN)

    def test_validation(self) -> None:
        native = self.native()
        _ = review.mark_row(self.path, native, MOMENT, self.root)
        delivery = change_routing.delivery_path(self.root / "reviews", self.path, native)
        validation = {"attempt": SLOT, "state": "sent", "feedback": "Check blue.", "recipients": [OWNER.id]}
        _ = delivery.write_text(json.dumps({"validation": validation}))

        def seed(item: records.ListItem, key: str) -> records.ListItem:
            details = {**item.record_details[key], "validation": validation}
            return replace(item, record_details={**item.record_details, key: details})

        item_changes.edit_change(self.path, native, seed)
        with patch.object(review, "end_row_scratch", return_value=[]):
            for _ in range(2):
                result = review.save_verdict(self.path, native, "works", self.root, validation_id=SLOT)
                self.assertIsInstance(result, review.VerdictSaved)
        saved = self.saved()
        self.assertEqual(saved.record_details[native].get("validation"), {**validation, "completed_validation": SLOT, "result": "works"})
        self.assertEqual([event.words for event in review_events.decode(item_changes.cells(saved, native)["Review log"])],
                         ["works"])

        first_day = item_changes.cells(saved, native)["Date"]
        first_event, = review_events.decode(item_changes.cells(saved, native)["Review log"])
        self.assertEqual(first_event.feedback_request_id, review.LIST_VERDICT_MARK + SLOT)

        def repeat(stage: str) -> None:
            with self.subTest(stage=stage):
                before = self.saved()
                data = delivery.read_bytes()
                success = review.save_verdict(self.path, native, "works", self.root, validation_id=SLOT)
                assert isinstance(success, review.VerdictSaved)
                self.assertIn(f"already has this verdict ({first_day})", success.lines[0])
                batch = self.root / "batch.json"
                _ = batch.write_text(json.dumps([{"op": "verdict", "production": "Studio", "row": native,
                                                  "list": str(self.path), "verdict": "works", "validation": SLOT}]))
                with patch.object(review, "production_doc", return_value=self.root):
                    self.assertEqual(review.batch(batch), success.lines)
                conflict = review.save_verdict(self.path, native, "not works: Red.", self.root,
                                               validation_id=SLOT, file_linked_report=True)
                assert isinstance(conflict, review.VerdictRefused)
                self.assertIn(f'has the verdict "works" from {first_day}', conflict.reason)
                self.assertEqual(self.saved(), before)
                self.assertEqual(delivery.read_bytes(), data)

        self.assertTrue(review.withdraw_row(self.path, native, "Wrong switch.", MOMENT, self.root))
        repeat("withdrawn")
        review.reopen_row(self.path, native, "Try again.", MOMENT, self.root)
        repeat("reopened")
        next_slots: change_page.StoredDeliverySlots = {"validation": {
            "attempt": "next", "state": "pending", "feedback": "Check red.", "recipients": [OWNER.id]}}
        change_page.save_change_slots(self.path, native, next_slots)
        _ = delivery.write_text(json.dumps(next_slots))
        repeat("next attempt open")
        with patch.object(review, "end_row_scratch", return_value=[]):
            second = review.save_verdict(self.path, native, "Fine now.", self.root, validation_id="next")
        self.assertIsInstance(second, review.VerdictSaved)
        events = review_events.decode(item_changes.cells(self.saved(), native)["Review log"])
        self.assertEqual([(entry.feedback_request_id, entry.words) for entry in events[-2:]],
                         [("next", "validate: Check red."),
                          (review.LIST_VERDICT_MARK + "next", "Fine now.")])
        repeat("next attempt complete")

    def test_change_question_turn(self) -> None:
        native = self.native()

        def ask(tag: str) -> None:
            change_page.save_change_slots(self.path, native, {"question": {
                "question_id": tag, "text": QUESTION,
                "delivery": {"state": "pending", "attempt": tag, "recipients": [OWNER.id]}}})
            item = self.saved()
            assert item.conversation
            self.assertEqual(item.conversation.turn, item.producer)

        ask(SLOT)
        change_page.save_change_slots(self.path, native, {
            "question": {"question_id": SLOT, "text": QUESTION, "answer": ANSWER},
            "answered_by": OWNER.id, "answered_at": MOMENT.isoformat()})
        replied = self.saved()
        assert replied.conversation
        self.assertEqual(replied.conversation.turn, list_exchange.ConversationTurn.NATE)
        ask("second-question")
        change_page.save_change_slots(self.path, native, {"validation": {
            "attempt": "check", "state": "pending", "feedback": "Check blue.", "recipients": [OWNER.id]}})
        checked = self.saved()
        assert checked.conversation
        self.assertEqual(checked.conversation.turn, list_exchange.ConversationTurn.NATE)
        self.assertIn(list_exchange.exchange_message_id(checked.filed_exchanges[-1]), checked.conversation.cancelled)

    def check_receipt(self, native: str, attempt: str, words: str, day: str) -> None:
        delivery = change_routing.delivery_path(self.root / "reviews", self.path, native)
        before = self.saved()
        data = delivery.read_bytes() if delivery.exists() else None
        success = review.save_verdict(self.path, native, words, self.root, validation_id=attempt)
        assert isinstance(success, review.VerdictSaved)
        self.assertIn(f"already has this verdict ({day})", success.lines[0])
        batch = self.root / "batch.json"
        _ = batch.write_text(json.dumps([{"op": "verdict", "production": "Studio", "row": native,
                                         "list": str(self.path), "verdict": words, "validation": attempt}]))
        with patch.object(review, "production_doc", return_value=self.root):
            self.assertEqual(review.batch(batch), success.lines)
        conflict = review.save_verdict(self.path, native, "not works: Red.", self.root, validation_id=attempt)
        assert isinstance(conflict, review.VerdictRefused)
        self.assertIn(f'has the verdict "{words}" from {day}', conflict.reason)
        self.assertEqual(self.saved(), before)
        self.assertEqual(delivery.read_bytes() if delivery.exists() else None, data)

    def test_migrated_validation(self) -> None:
        native = self.native()
        _ = review.mark_row(self.path, native, MOMENT, self.root)
        attempt = "5373d860ff3a990f544e584e212d37ca5fcd7f626508f0add8e6c3660aea1b01"
        words = "works (validated by the showrunner: on main, a cloud row opens)"
        fields = {"completed_validation": attempt, "handed_at": "2026-12-03T20:03:59.878342-05:00"}
        delivery = change_routing.delivery_path(self.root / "reviews", self.path, native)
        _ = delivery.write_text(json.dumps({**fields, "validation": None}))

        def migrate(item: records.ListItem, key: str) -> records.ListItem:
            facts = change_move.details(self.path, {"Verdict": words, "Date": "2026-12-03"}, {**fields, "validation": None})
            details = {**item.record_details[key], "verdict": facts.get("verdict"), "validation": facts.get("validation"),
                       "earlier_validations": [{"attempt": "old", "completed_validation": "old"}]}
            return replace(item, record_details={**item.record_details, key: details})

        item_changes.edit_change(self.path, native, migrate)
        old = review.save_verdict(self.path, native, words, self.root, validation_id="old")
        assert isinstance(old, review.VerdictRefused)
        self.assertIn("no open question", old.reason)
        self.check_receipt(native, attempt, words, "2026-12-03")
        stamp = datetime.fromisoformat("2026-12-04T12:00:00-05:00")
        self.assertTrue(review.withdraw_row(self.path, native, "Wrong switch.", stamp, self.root))
        self.check_receipt(native, attempt, words, "2026-12-03")
        review.reopen_row(self.path, native, "Try again.", stamp, self.root)
        change_page.save_change_slots(self.path, native, {"validation": {
            "attempt": "later", "state": "pending", "feedback": "Check red.", "recipients": [OWNER.id]}})
        review.record_review_log(self.path, native, words, self.root, feedback_request_id=review.LIST_VERDICT_MARK + "later")
        self.check_receipt(native, attempt, words, "2026-12-03")

    def test_page_validation(self) -> None:
        native = self.native()
        _ = review.mark_row(self.path, native, MOMENT, self.root)
        root = self.root / "reviews"
        status = change_page.DeliveryStatus(root)
        delivery = change_routing.delivery_path(root, self.path, native)
        fields: change_page.StoredDeliverySlots = {"waiting_why": "Check the switch.", "validation": {
            "attempt": SLOT, "state": "pending", "feedback": "Check blue.", "recipients": [OWNER.id]}}
        change_page.save_change_slots(self.path, native, fields)
        _ = delivery.write_text(json.dumps(fields))
        review_later.save(native, datetime.fromisoformat("2099-01-01T00:00:00-05:00"))
        target = review.LinkedVerdictTarget(MORTY.id, self.identity, "page", SLOT)
        cleanup = replace(review.PendingVerdictCleanup.for_row(root, self.path, native), verdict="works", list_target=target)
        cleanup.save()
        result = review.save_verdict(self.path, native, "works", self.root, cleanup=cleanup)
        self.assertIsInstance(result, review.VerdictSaved)
        saved = self.saved()
        event = review_events.decode(item_changes.cells(saved, native)["Review log"])[-1]
        self.assertEqual(event.feedback_request_id, review.LIST_VERDICT_MARK + "page")
        day = event.time.date().isoformat()
        expected = {**fields.get("validation", {}), "completed_validation": SLOT, "result": "works"}
        self.assertEqual(saved.record_details[native].get("validation"), {**expected, "waiting_why": "Check the switch."})
        change_page.apply_saved_linked_verdict(cleanup, status)
        self.assertEqual(self.saved().record_details[native].get("validation"), expected)
        self.assertNotIn(native, review_later.times())
        self.assertFalse(delivery.exists())
        self.check_receipt(native, SLOT, "works", day)
        self.assertTrue(review.withdraw_row(self.path, native, "Wrong switch.", MOMENT, self.root))
        self.check_receipt(native, SLOT, "works", day)
        review.reopen_row(self.path, native, "Try again.", MOMENT, self.root)
        for attempt in ("replaced", "next"):
            fields["validation"] = {"attempt": attempt, "state": "pending", "feedback": "Check red.", "recipients": [OWNER.id]}
            change_page.save_change_slots(self.path, native, fields)
            _ = delivery.write_text(json.dumps(fields))
        before = self.saved()
        data = delivery.read_bytes()
        change_page.apply_saved_linked_verdict(cleanup, status)
        self.assertEqual(self.saved(), before)
        self.assertEqual(delivery.read_bytes(), data)
        self.check_receipt(native, SLOT, "works", day)
        details = cast(new_records.ChangeDetails, before.record_details[native])
        replaced = item_changes.validation_attempt(details, "replaced")
        assert replaced
        self.assertNotIn("result", replaced)
        self.assertEqual(item_changes.finish_validation(before, native, "replaced", "works"), before)

    def test_validation_history(self) -> None:
        native = self.native()
        first: change_page.StoredDeliverySlots = {
            "validation": {"attempt": SLOT, "state": "sent", "feedback": "Check blue.", "recipients": [OWNER.id]},
            "waiting_why": "Check the light.", "handed_at": MOMENT.isoformat()}
        change_page.save_change_slots(self.path, native, first)
        item_changes.edit_change(self.path, native, lambda item, key: item_changes.finish_validation(item, key, SLOT, "Red."))
        for _ in range(2):
            change_page.save_change_slots(self.path, native, {"validation": {
                "attempt": "next", "state": "sent", "feedback": "Check again.", "recipients": [MORTY.id]}})
        change_page.save_change_slots(self.path, native, {})
        saved = self.saved()
        details = cast(new_records.ChangeDetails, saved.record_details[native])
        expected = {**first.get("validation", {}), "waiting_why": first.get("waiting_why"),
                    "handed_at": MOMENT.isoformat(), "completed_validation": SLOT, "result": "Red."}
        self.assertEqual(details.get("earlier_validations"), [expected])
        self.assertEqual(item_changes.validation_attempt(details, SLOT), expected)
        self.assertEqual(item_changes.validation_attempt(details, "next"), {
            "attempt": "next", "state": "sent", "feedback": "Check again.", "recipients": [MORTY.id],
            "completed_validation": "next"})
        self.assertEqual(item_changes.finish_validation(saved, native, SLOT, "Late."), saved)

    def test_verdict_history(self) -> None:
        saved = self.saved()
        for words in ("works", "not works", "works", ""):
            cells = item_changes.cells(saved, KEY)
            cells.update(Verdict=words, Date="2026-12-21")
            saved = item_changes.changed_cells(saved, KEY, cells)
        self.assertNotIn("verdict", saved.record_details[KEY])
        self.assertEqual(saved.record_details[KEY].get("earlier_verdicts"),
                         [{"words": words, "date": "2026-12-21"} for words in ("works", "not works")])

    def test_item_verdict(self) -> None:
        attempt = "list-" + SLOT
        the_list.apply_linked_change_fault(MORTY.id, self.identity, KEY, attempt, "Still red.")
        before = self.saved()
        cells = item_changes.cells(before, KEY)
        self.assertEqual(review.linked_verdict_for_attempt(cells, attempt), "Still red.")
        fault, = review_events.decode(cells["Review log"])
        self.assertEqual(fault.who, "nate")
        review.record_review_log(self.path, "C1", ASK.words, self.root, feedback_request_id="prompt", before=fault)
        after = self.saved()
        self.assertEqual(records.change_verdicts(after, KEY), records.change_verdicts(before, KEY))
        self.assertEqual(review_events.decode(item_changes.cells(after, KEY)["Review log"])[-1], fault)
        duplicate = change_move.event(KEY, replace(fault, words="not works: Still red."))
        merged = replace(after, log=(*after.log, duplicate))
        self.assertEqual([event.words for event in review_events.decode(item_changes.cells(merged, KEY)["Review log"])],
                         [ASK.words, "not works: Still red."])

        for form in ("item", "standalone", "Review page"):
            for words in ("Works on the Mac, but fails on Linux.", "Fine at first, then crashes."):
                with self.subTest(form=form, words=words):
                    item = self.add("Keep the shared report open")
                    bug = records.ListReport(records.ReportKind.BUG, "investigation/" + item.id, "A fault.")
                    store = records.item_store(MORTY.id)
                    with store.locked():
                        the_list.save_item(store, records.with_report(item, bug))
                    key = item_changes.save(self.path, item.id, "The switch is blue.", {
                        "request": SLOT, "producer": OWNER.id, "merge": "", "listing": self.path.name,
                        "check": "Press it.", "live": "2026-12-21", "image": "", "production": "Studio",
                        "from_record": True, "urgency": ""}, False)["#"]
                    published = records.load(MORTY.id, item.id)
                    expected = words if form == "item" else "not works: " + words
                    for _ in range(2):
                        if form == "item":
                            the_list.apply_linked_change_fault(MORTY.id, item.id, key, attempt, words)
                        else:
                            if form == "Review page":
                                page = change_page.ReviewPage(self.path, self.root, (key,), "")
                                assignment = change_routing.ChangeAssignment(change_routing.UnroutedChange(""), self.root)
                                current = item_changes.cells(records.load(MORTY.id, item.id), key)
                                _ = review_actions.file_change_work(page, current, assignment, "not works", words)
                            _ = review.record_verdict(self.path, key, expected, MOMENT.date(), self.root,
                                                      file_linked_report=form == "standalone")
                    saved = records.load(MORTY.id, item.id)
                    projected = item_changes.cells(saved, key)
                    self.assertEqual(review.current_verdict(projected),
                                     review.CurrentChangeVerdict(review.ChangeVerdictKind.NOT_WORKS, expected, fault_pressed=True))
                    entry, = review_events.decode(projected["Review log"])
                    self.assertEqual(entry.words, expected)
                    if form == "item":
                        dated = replace(entry, time=datetime.fromisoformat("2026-12-01T12:00:00-05:00"))
                        row = {"Review log": review_events.encode((dated,)), "Verdict": "works"}
                        for day in ("2026-12-01", "", "unknown"):
                            self.assertEqual(review.current_verdict({**row, "Date": day}),
                                             review.CurrentChangeVerdict(review.ChangeVerdictKind.NOT_WORKS, words, fault_pressed=True))
                        self.assertEqual(review.current_verdict({**row, "Date": "2026-12-02"}),
                                         review.CurrentChangeVerdict(review.ChangeVerdictKind.WORKS, "works", fault_pressed=False))
                    self.assertEqual(len(records.change_verdicts(saved, key)), int(form == "item"))
                    self.assertEqual(records.item_reports(saved), records.item_reports(published))
                    self.assertEqual((saved.reviews, saved.producer), (published.reviews, published.producer))
                    the_list.close_reports(bug.kind, bug.evidence_key, "Fixed.", source="nate")
                    self.assertEqual(records.load(MORTY.id, item.id), saved)

    def test_fault(self) -> None:
        native = self.native()
        target = review.LinkedVerdictTarget(MORTY.id, self.identity, SLOT)
        fault = "not works: The light stays off."
        cleanup = replace(review.PendingVerdictCleanup.for_row(self.root / "reviews", self.path, native),
                          list_target=target, verdict=fault)
        for _ in range(2):
            _ = review.save_verdict(self.path, native, fault, self.root, cleanup=cleanup)
        result = item_changes.cells(self.saved(), native)
        self.assertNotIn("Verdict", result)
        self.assertEqual(review.linked_verdict_for_attempt(result, SLOT), fault)
        self.assertEqual(len(review_events.decode(result["Review log"])), 1)

    def test_picture(self) -> None:
        native = self.native()
        shot = self.root / "shot.png"
        _ = shot.write_bytes(b"green")
        green = image_store.register_change(shot)
        _ = shot.write_bytes(b"blue")
        blue = image_store.register_change(shot)
        for number, image in (("C1", green), (native, green), ("C1", blue)):
            _ = review.edit_row(self.path, number, review.KeepRowText(), MOMENT.date(), self.root, image=image)
        self.assertEqual(item_changes.cells(self.saved(), KEY)["Image"], blue)
        self.assertEqual(item_changes.cells(self.saved(), native)["Image"], green)
        self.assertTrue(image_store.change_image(self.root / "reviews", green))

    def test_queue(self) -> None:
        native = self.native()
        queue = review.ChangeQueue("studio", [urgency.Entry(native, item_changes.cells(self.saved(), native))])
        _ = next_item.move_to_end(next_item.CHANGE, self.root, key=native, prepared=queue)
        self.assertIn(native, urgency.ended("studio"))

    def test_close_backfill(self) -> None:
        native = self.native()
        keys = {(self.identity, "bcdef123")}
        self.assertEqual(review.close_backfilled_entries(keys, "works", self.root, MOMENT.date(), write=True), [native])
        self.assertEqual(item_changes.cells(self.saved(), native)["Verdict"], "works")
        self.assertNotIn("Verdict", item_changes.cells(self.saved(), KEY))


    def test_link(self) -> None:
        native = self.native()
        code, _, errors = run("clear-item", "--list", str(self.path), "--row", native, "--item", self.identity)
        self.assertEqual((code, errors), (0, ""))
        self.assertEqual(item_changes.cells(self.saved(), native)["Item"], "")
        review.save_item_link(self.path, native, self.identity, self.root)
        self.assertEqual(item_changes.cells(self.saved(), native)["Item"], self.identity)

    def close_item(self) -> None:
        with (patch.object(change_routing.StaffRouting, "production", return_value=self.root),
              patch.object(review, "end_row_scratch", return_value=[])):
            _ = the_list.close(MORTY.id, self.identity, "Done.", source=records.PAGE_SOURCE)

    def open_check(self, key: str, attempt: str = SLOT) -> Path:
        """Start a check of this change that waits for its result. Give its delivery file."""
        _ = review.mark_row(self.path, key, MOMENT, self.root)
        validation = {"attempt": attempt, "state": "sent", "feedback": "Check blue.", "recipients": [OWNER.id]}
        delivery = change_routing.delivery_path(self.root / "reviews", self.path, key)
        _ = delivery.write_text(json.dumps({"validation": validation}))
        item = self.saved()
        details = item.record_details[key] | {"validation": validation}
        store = records.item_store(MORTY.id)
        with store.locked():
            the_list.save_item(store, replace(item, record_details=item.record_details | {key: details}))
        item_changes.drop_index()
        return delivery

    def test_a_repeated_close_leaves_changes_added_after_reopening(self) -> None:
        notice = the_list.PageItemNotice("request", "The item was removed.", "remove")

        def remove() -> records.ListItem:
            return the_list.close(MORTY.id, self.identity, "Removed by nate.", source=records.PAGE_SOURCE, notice=notice)

        with self.cleanup_without_locks():
            _ = remove()
        _ = the_list.reopen(MORTY.id, self.identity, source=OWNER.name)
        native = self.native()
        reopened = self.saved()
        self.assertEqual(remove(), reopened)
        self.assertFalse(item_changes.cells(self.saved(), native).get("Verdict"))

    def test_a_failed_action_keeps_the_close_and_runs_the_cleanup(self) -> None:
        native = self.native()

        def fail() -> None:
            raise TypeError("bad value")

        with self.cleanup_without_locks(), redirect_stderr(StringIO()) as error, after_locks.lock_scope():
            after_locks.run_after_locks(fail)
            closed = the_list.close(MORTY.id, self.identity, "Done.", source=records.PAGE_SOURCE)
        self.assertIs(closed.state, records.ItemState.CLOSED)
        self.assertEqual(item_changes.cells(self.saved(), native)["Verdict"], "works")
        self.assertIn("TypeError: bad value", error.getvalue())

    def test_a_close_that_stops_after_its_write_has_each_verdict(self) -> None:
        """A stop between the close and the verdicts left a Closed item with an open change (List 6486)."""
        native = self.native()
        _ = self.open_check(native)
        with patch.object(review, "finish_close_verdicts", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.close_item()
        saved = self.saved()
        self.assertIs(saved.state, records.ItemState.CLOSED)
        for key in (KEY, native):
            with self.subTest(key=key):
                self.assertEqual(item_changes.cells(saved, key).get("Verdict"), "works")
                self.assertEqual(review_events.decode(item_changes.cells(saved, key)["Review log"])[-1].who, "nate")
        details = cast(new_records.ChangeDetails, saved.record_details[native])
        self.assertIsNone(item_changes.pending_validation(details))

    def test_a_change_that_cannot_get_a_verdict_does_not_stop_the_close(self) -> None:
        native, write = self.native(), item_changes.changed_cells

        def fail(item: records.ListItem, key: str, row: dict[str, str]) -> records.ListItem:
            if key == KEY:
                raise ValueError("The row is damaged.")
            return write(item, key, row)

        with patch.object(item_changes, "changed_cells", fail), redirect_stderr(StringIO()) as output:
            self.close_item()
        saved = self.saved()
        self.assertIs(saved.state, records.ItemState.CLOSED)
        self.assertIn(f"Could not save Works for {KEY}: ValueError: The row is damaged.", output.getvalue())
        self.assertEqual([item_changes.cells(saved, key).get("Verdict") for key in (KEY, native)], [None, "works"])

    def test_a_close_keeps_a_withdrawn_change_and_a_fault(self) -> None:
        native = self.native()
        self.assertTrue(review.withdraw_row(self.path, "C1", "Wrong switch.", MOMENT, self.root))
        fault = "not works: The light stays off."
        cleanup = replace(review.PendingVerdictCleanup.for_row(self.root / "reviews", self.path, native),
                          list_target=review.LinkedVerdictTarget(MORTY.id, self.identity, SLOT), verdict=fault)
        _ = review.save_verdict(self.path, native, fault, self.root, cleanup=cleanup)
        before = self.saved()
        self.close_item()
        saved = self.saved()
        self.assertIs(saved.state, records.ItemState.CLOSED)
        for key in (KEY, native):
            self.assertEqual(item_changes.cells(saved, key), item_changes.cells(before, key))

    def check_again(self, key: str) -> None:
        """Open this change again and start a newer check with a Later time."""
        self.assertTrue(review.withdraw_row(self.path, key, "Wrong switch.", MOMENT, self.root))
        review.reopen_row(self.path, key, "Try again.", MOMENT, self.root)
        _ = self.open_check(key, "f" * 24)
        review_later.save(key, datetime.fromisoformat("2099-01-01T00:00:00-05:00"))

    def test_a_close_leaves_a_change_that_opens_again_during_the_cleanup_of_another(self) -> None:
        native, ended = self.native(), list[str]()
        delivery = self.open_check(native)

        def end(_path: Path, key: str) -> list[str]:
            if not ended:
                Context().run(self.check_again, native)
            ended.append(key)
            return []

        with patch.object(review, "end_row_scratch", end):
            _ = the_list.close(MORTY.id, self.identity, "Done.", source=records.PAGE_SOURCE)
        self.assertEqual(len(ended), 1)
        self.assertNotIn(native, ended)
        self.assertIn("f" * 24, delivery.read_text())
        self.assertIn(native, review_later.times())

    def test_a_close_leaves_the_check_of_a_change_that_is_open_again(self) -> None:
        native, finish = self.native(), review.finish_close_verdicts
        delivery = self.open_check(native)

        def finish_after_a_new_check(keeper: staff.StaffId, before: records.ListItem, item: records.ListItem) -> None:
            self.check_again(native)
            finish(keeper, before, item)

        with (patch.object(review, "finish_close_verdicts", finish_after_a_new_check),
              patch.object(review, "end_row_scratch", return_value=[]) as ended):
            _ = the_list.close(MORTY.id, self.identity, "Done.", source=records.PAGE_SOURCE)
        self.assertNotIn(native, [cast(str, call.args[1]) for call in ended.call_args_list])
        self.assertIn("f" * 24, delivery.read_text())
        self.assertIn(native, review_later.times())

    def test_a_restart_clears_the_check_after_a_stop_in_the_cleanup(self) -> None:
        native = self.native()
        delivery = self.open_check(native)
        review_later.save(native, datetime.fromisoformat("2099-01-01T00:00:00-05:00"))
        with patch.object(review, "_clear_closed_check", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.close_item()
        with patch.object(review, "end_row_scratch", return_value=[]):
            change_page.recover_pending(change_page.DeliveryStatus(self.root / "reviews"))
        self.assertNotIn(native, review_later.times())
        self.assertNotIn('"state": "sent"', delivery.read_text() if delivery.exists() else "")
        self.assertFalse(list((self.root / "reviews").glob(review.VERDICT_CLEANUP_PREFIX + "*")))

    def test_close(self) -> None:
        native = self.native()
        with (patch.object(change_routing.StaffRouting, "production", return_value=self.root),
              patch.object(review, "end_row_scratch", return_value=[])):
            _ = the_list.close(MORTY.id, self.identity, "Done.", source="nate, in the tab of morty",
                               assigned_to=the_list.ListCloseCaller(MORTY, False))
        cells = item_changes.cells(self.saved(), native)
        self.assertEqual(cells["Verdict"], "works")
        event, = review_events.decode(cells["Review log"])
        self.assertEqual((event.who, event.words), (MORTY.name, "works"))

    def test_a_read_tells_the_missing_agent_holder(self) -> None:
        native = self.native(DWIGHT.id)
        _ = staff.move_duty(staff.Duty.UNROUTED_ALERTS, OWNER.id)
        _ = staff.move_duty(staff.Duty.MISSING_AGENT_QUESTIONS, MORTY.id)
        _ = staff.set_hold(DWIGHT.id, staff.Exited(MOMENT.isoformat(), "nate", "The work ended."))
        _ = write_config_fixture(conf.path("review_links"), "unrouted_alert_recipient=unrouted-alerts\n")
        with (production_staff_record(), patch.object(unrouted_alert, "send_message") as send,
              patch.object(change_routing.StaffRouting, "production", return_value=self.root)):
            _ = review.review_routing((self.path,)).owner_and_production(self.path, item_changes.cells(self.saved(), native))
        send.assert_called_once()
        self.assertEqual(cast(str, send.call_args.args[0]), f"staff:{MORTY.id}",
                         "The read sent the alert to the unrouted-alerts holder.")

    def test_close_completes_an_open_check(self) -> None:
        native = self.native()
        delivery = self.open_check(native)
        validation = cast(dict[str, object], json.loads(delivery.read_text())["validation"])
        review_later.save(native, datetime.fromisoformat("2099-01-01T00:00:00-05:00"))
        self.close_item()
        saved = self.saved()
        self.assertEqual(saved.record_details[native].get("validation"),
                         {**validation, "completed_validation": SLOT, "result": "works"})
        self.assertEqual(json.loads(delivery.read_text()), {"validation": None, "completed_validation": SLOT})
        self.assertNotIn(native, review_later.times())
        self.assertFalse(list((self.root / "reviews").glob(review.VERDICT_CLEANUP_PREFIX + "*")))
        event, = review_events.decode(item_changes.cells(saved, native)["Review log"])
        day = event.time.date().isoformat()
        for stage in ("closed", "withdrawn", "reopened"):
            if stage == "withdrawn":
                self.assertTrue(review.withdraw_row(self.path, native, "Wrong switch.", MOMENT, self.root))
            elif stage == "reopened":
                review.reopen_row(self.path, native, "Try again.", MOMENT, self.root)
            with self.subTest(stage=stage):
                before = self.saved()
                result = review.save_verdict(self.path, native, "works", self.root, validation_id=SLOT)
                assert isinstance(result, review.VerdictSaved)
                self.assertIn(f"already has this verdict ({day})", result.lines[0])
                self.assertEqual(self.saved(), before)

    def answered_staff_question(self) -> tuple[records.ListItem, str]:
        """File a staff question with a linked Change. Its answer is not on the List yet, so the close saves the item last."""
        def write(log: str) -> update_registration.QuestionRecord:
            record = update_registration.QuestionRecord(record_store.default_question_folder(MORTY.id) / "which-switch.md",
                MORTY.id, OWNER.id, update_registration.OutstandingItem(
                    since=MOMENT.strftime("%Y-%m-%dT%H:%M"), text="Choose a switch", asked_by=OWNER.id,
                    question="Which switch?", review_log=log), "open")
            update_registration.write_question_record(record)
            return record

        record = write("")
        answer_sources.file_saved_question(record, staff.snapshot(), required=True)
        route = the_list.exchange_reservation(update_registration.staff_question_source_key(record))
        assert isinstance(route, the_list.ExchangeDestination)
        self.assertEqual(route.destination.keeper, MORTY.id)
        self.identity = f"L{route.destination.number}"
        native = self.native()
        _ = write(review_events.encode((review_events.ReviewLog(MOMENT, "nate", "answer: The blue switch."),)))
        return self.saved(), native

    def close_staff_question(self) -> records.ListItem:
        with (patch.object(change_routing.StaffRouting, "production", return_value=self.root),
              patch.object(review, "end_row_scratch", return_value=[])):
            return the_list.close(MORTY.id, self.identity, "The blue switch.", source=OWNER.name,
                                  assigned_to=the_list.ListCloseCaller(OWNER, False))

    def test_a_staff_question_close_and_an_added_change_both_end(self) -> None:
        _, native = self.answered_staff_question()
        shot = self.root / "shot.png"
        _ = shot.write_bytes(b"light")
        change = Visible("New light", "Press it", "A green light.", image=image_store.register_change(shot))
        image_lock = self.root.resolve() / "reviews/.change-image-references.lock"
        adding = Event()
        closer = current_thread()
        image_references, finish_verdicts = review.image_reference_lock, review.finish_close_verdicts
        added: list[Future[list[str]]] = []

        @contextmanager
        def images() -> Generator[None]:
            if current_thread() is closer:
                with image_references():
                    yield
                return
            if file_lock.probe_existing_exclusive(image_lock) is file_lock.LockAvailability.HELD:
                adding.set()
            with image_references():
                adding.set()
                yield

        def add() -> list[str]:
            return review.append_rows(self.path, [change], MOMENT.date(), "", self.root, producers=[MORTY.id],
                                      record=staff.snapshot(), bind_items=True)

        def finish_after_the_add_waits(keeper: staff.StaffId, before: records.ListItem, item: records.ListItem) -> None:
            # The close saved the item. It holds no lock here.
            added.append(worker.submit(add))
            added[0].add_done_callback(lambda _: adding.set())
            self.assertTrue(adding.wait(TEST_HANG_GUARD_SECS))
            finish_verdicts(keeper, before, item)

        # The limit ends the wait for the image lock when the new Change holds it and waits for the destination lock.
        with (patch.object(review, "image_reference_lock", images),
              patch.object(review, "finish_close_verdicts", finish_after_the_add_waits),
              ThreadPoolExecutor(1) as worker, file_lock.wait_limit(2)):
            closed = self.close_staff_question()
            line, = added[0].result(TEST_HANG_GUARD_SECS)
        self.assertIs(closed.state, records.ItemState.CLOSED)
        self.assertIn("New light", line)
        cells = item_changes.cells(self.saved(), native)
        self.assertEqual(cells.get("Verdict"), "works")
        event, = review_events.decode(cells["Review log"])
        self.assertEqual((event.who, event.words), (OWNER.name, "works"))

    def test_a_change_linked_before_the_locks_of_a_staff_question_close_keeps_the_lock_order(self) -> None:
        linked, native = self.answered_staff_question()
        before = replace(linked, reviews=(), record_details={})
        load, owner_lock = records.load, update_registration.filed_staff_question_lock
        root = self.root.resolve() / "reviews"
        held: list[file_lock.LockAvailability] = []

        def load_before_the_link(keeper: staff.StaffId, identity: str, *, sources: list[Path] | None = None) -> records.ListItem:
            return load(keeper, identity, sources=sources) if held or identity != linked.id else before

        @contextmanager
        def lock_owner(owner: staff.StaffId, filename: str) -> Generator[None]:
            held.extend(file_lock.probe_existing_exclusive(root / name)
                        for name in (".review-link-delivery.lock", ".change-image-references.lock"))
            with owner_lock(owner, filename):
                yield

        with (patch.object(records, "load", load_before_the_link),
              patch.object(update_registration, "filed_staff_question_lock", lock_owner)):
            closed = self.close_staff_question()
        self.assertEqual(held, [file_lock.LockAvailability.HELD] * 2)
        self.assertIs(closed.state, records.ItemState.CLOSED)
        self.assertEqual(item_changes.cells(self.saved(), native).get("Verdict"), "works")

    @contextmanager
    def cleanup_without_locks(self) -> Generator[None]:
        """The cleanup waits for the delivery lock. A holder of that lock can wait for a List lock or an owner lock."""
        finish, ended = review.finish_close_verdicts, list[str]()

        def finish_without_locks(keeper: staff.StaffId, before: records.ListItem, item: records.ListItem) -> None:
            self.assertFalse(record_store.holds_list_lock())
            for owner in (MORTY.id, OWNER.id):
                lock = update_registration.outstanding_path_for_owner(owner).with_suffix(".lock")
                self.assertIsNot(file_lock.probe_existing_exclusive(lock), file_lock.LockAvailability.HELD)
            finish(keeper, before, item)
            ended.append(item.id)

        with (patch.object(change_routing.StaffRouting, "production", return_value=self.root),
              patch.object(review, "finish_close_verdicts", finish_without_locks),
              patch.object(review, "end_row_scratch", return_value=[])):
            yield
        self.assertEqual(ended, [self.identity])

    def assert_no_verdict_at_close(self, native: str, delivery: Path) -> None:
        saved = self.saved()
        self.assertIs(saved.state, records.ItemState.CLOSED)
        self.assertFalse(item_changes.cells(saved, native).get("Verdict"))
        self.assertEqual(json.loads(delivery.read_text())["validation"]["attempt"], SLOT)

    def assert_works_at_close(self, native: str, delivery: Path, who: str = "nate") -> None:
        saved = self.saved()
        self.assertIs(saved.state, records.ItemState.CLOSED)
        cells = item_changes.cells(saved, native)
        self.assertEqual(cells.get("Verdict"), "works")
        event = review_events.decode(cells["Review log"])[-1]
        self.assertEqual((event.who, event.words), (who, "works"))
        self.assertEqual(json.loads(delivery.read_text()), {"validation": None, "completed_validation": SLOT})

    def open_staff_question(self) -> tuple[update_registration.QuestionRecord, str, Path]:
        """Save a question on its List item. Link one Change with an open check."""
        record = registered_question()
        self.identity = record.path.stem
        native = self.native()
        return record, native, self.open_check(native)

    def test_an_answer_in_a_question_gives_works_to_its_open_change(self) -> None:
        _, native, delivery = self.open_staff_question()
        conversation = self.saved().conversation
        assert conversation is not None
        with self.cleanup_without_locks():
            _ = the_list.save_message(MORTY.id, self.identity, sender=list_exchange.Nate.USER, words="The blue switch.",
                                      action=list_exchange.ConversationAction.ANSWER, reply_to=conversation.first,
                                      request="answer")
        self.assert_works_at_close(native, delivery)

    def test_answer_words_in_a_closed_registration_give_works(self) -> None:
        for recorder, who in (("", "nate"), ("nate", "nate"), (OWNER.id, f"nate, recorded by {OWNER.name}")):
            with self.subTest(recorder=recorder):
                record, native, delivery = self.open_staff_question()
                if recorder:
                    record.item["closed_by"] = recorder
                with self.cleanup_without_locks():
                    the_list.save_question_registration(replace(record, status="closed", answer_words="The blue switch.",
                                                                closing_action="answer" if recorder else None))
                self.assert_works_at_close(native, delivery, who)

    def test_an_answer_in_a_session_gives_works_and_a_withdrawal_gives_no_verdict(self) -> None:
        scope = update_registration.ProducerQuestions(MORTY)
        actions: tuple[update_registration.QuestionAction, ...] = ("answer", "withdraw")
        for action in actions:
            with self.subTest(action=action):
                record, native, delivery = self.open_staff_question()
                with self.cleanup_without_locks() if action == "answer" else nullcontext():
                    _ = update_registration.write_selected_item(record, scope, action, lambda item, moment: None,
                                                                close=True, closed_by=OWNER.name, protect_followup=True)
                if action == "answer":
                    self.assert_works_at_close(native, delivery, f"nate, recorded by {OWNER.name}")
                else:
                    self.assert_no_verdict_at_close(native, delivery)

    def test_a_filed_question_that_ended_with_no_answer_gives_no_verdict(self) -> None:
        linked, _ = self.answered_staff_question()
        native = self.native()
        delivery = self.open_check(native)
        exchange, = linked.filed_exchanges
        with the_list.lock_exchange_source(exchange.source_key) as source:
            _ = the_list.file_exchanges(source, (replace(exchange, answer=list_exchange.QuestionWithoutAnswer.CLOSED),),
                                        exchange.question, linked=the_list.NextNumber.AVAILABLE, owner=OWNER.id,
                                        members=staff.snapshot())
        self.assert_no_verdict_at_close(native, delivery)

    def test_an_answer_in_the_private_copy_gives_works_to_the_open_change(self) -> None:
        members = staff.snapshot()
        private = records.UnallocatedQuestions(MORTY.id)
        record = update_registration.QuestionRecord(private.path("L1"), MORTY.id, OWNER.id,
            update_registration.OutstandingItem(since=MOMENT.strftime("%Y-%m-%dT%H:%M"), text="Choose a switch",
                                                asked_by=OWNER.id, question="Which switch?", review_id="Q1"), "open")
        answer_sources.create_question(record, members)
        original = records.load_question_item(record.path)
        the_list.allocate_saved_question(record, members)
        public, = (item for item in the_list.records(MORTY.id) if item.native_question == original.native_question)
        self.identity = public.id
        native = self.native()
        delivery = self.open_check(native)
        # Restore the private copy with a later answer, as if the link write stopped after the public save.
        assert original.conversation is not None
        answer = list_exchange.Message("answer", list_exchange.Nate.USER, "The blue switch.", MOMENT,
            reply_to=original.conversation.first, action=list_exchange.ConversationAction.ANSWER)
        with private.locked():
            the_list.save_item(private, replace(original, conversation=original.conversation.append(answer)))
        _ = update_registration.question_link(record).write_text(f"{record.owner}/{record.path.name}\n")
        with self.cleanup_without_locks():
            the_list.allocate_saved_question(record, members)
        self.assert_works_at_close(native, delivery)

    def test_a_migrated_question_gives_works_to_its_open_change(self) -> None:
        native = self.native()
        delivery = self.open_check(native)
        key = f"question/{MORTY.id}/which-switch.md"
        answer = list_exchange.ExchangeAnswer("The blue switch.", MOMENT, list_exchange.AnswerRead.NOT_TRACKED)
        exchange = list_exchange.FiledExchange(list_exchange.Source.STAFF_QUESTION, key, "initial",
            list_exchange.Direction.QUESTION_TO_NATE, "Which switch?", MOMENT, OWNER.id, list_exchange.Nate.USER, answer)
        store = records.item_store(MORTY.id)
        with store.locked():
            the_list.save_item(store, replace(self.saved(), item_type=records.ItemType.QUESTION, filed_exchanges=(exchange,)))
        with self.cleanup_without_locks():
            the_list.migrate_question_item(MORTY.id, self.identity,
                                           records.NativeQuestionItem(records.QuestionItemKind.TO_NATE, key))
        self.assert_works_at_close(native, delivery)

    def test_an_old_row_with_a_wrong_value_does_not_stop_the_close(self) -> None:
        native = self.native()
        good = self.saved().record_details[native]
        for name, value, cause in (("live", None, "TypeError"), ("verdict", "works", "TypeError"),
                                   ("validation", "sent", "AttributeError")):
            with self.subTest(name=name), redirect_stderr(StringIO()) as output:
                item = self.saved()
                item = replace(item, record_details=item.record_details | {native: good | {name: value}})
                closed = review.with_close_verdicts(item, "nate")
                self.assertIn(f"Could not save Works for {native}: {cause}: ", output.getvalue())
                self.assertEqual(closed.record_details[native], item.record_details[native])
                self.assertEqual(item_changes.cells(closed, KEY).get("Verdict"), "works")

    def test_answer_read_takes_the_image_lock_without_a_lists_folder(self) -> None:
        root = self.root.resolve() / "reviews"
        locks = (root / ".review-link-delivery.lock", root / ".change-image-references.lock")
        for folder in (self.path.parent, self.root / "missing"):
            with self.subTest(folder=folder.name), patch.dict(os.environ, {"CHANGE_REVIEW_DIR": str(folder)}):
                with review.linked_answer_read_lock(root):
                    self.assertEqual([file_lock.probe_existing_exclusive(lock) for lock in locks],
                                     [file_lock.LockAvailability.HELD] * 2)
                self.assertEqual([file_lock.probe_existing_exclusive(lock) for lock in locks],
                                 [file_lock.LockAvailability.AVAILABLE] * 2)

    def test_close_hidden(self) -> None:
        native = self.native()
        reason = "Only the test changes."
        words = f"{delivery_store.NO_VISIBLE_CHANGE}: {reason}"
        change = Visible(words, "Read the test", "The check passes.")
        line = review.edit_row(self.path, native, change, MOMENT.date(), self.root)
        record = delivery_store.DeliveryRecord("test", self.identity, delivery_store.DeliveryKind.MERGE, "bcdef123",
            "main", (), (), delivery_store.NoVisibleChange(reason, OWNER.name), MOMENT.isoformat())
        with patch.object(delivery_store, "records_for_merge", return_value=[record]):
            review.close_confirmed_hidden(self.path, [line], record.merge, self.root, MOMENT.date())
        result = item_changes.cells(self.saved(), native)
        self.assertEqual(review.current_verdict(result).kind, review.ChangeVerdictKind.WORKS)
        self.assertIn(OWNER.name, review_events.decode(result["Review log"])[-1].words)

    def test_aliases(self) -> None:
        native = self.native()
        before = self.saved()
        self.assertEqual(review.join_lists("sdlc", "builds"), ["Changes are on the List now, so join-lists wrote nothing."])
        self.assertEqual(run("backfill-items"), (0, "Changes are on the List now, so backfill-items wrote nothing.\n", ""))
        with redirect_stdout(StringIO()) as output:
            _ = review.rename_list("sdlc", "builds", lambda: None)
        self.assertEqual(output.getvalue(), "Changes are on the List now, so the rename changed no change list.\n")
        self.assertEqual(self.saved(), before)
        for key in (KEY, native):
            self.assertEqual(item_changes.path_for(self.path.parent, key), self.path)

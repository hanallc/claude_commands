"""Check List 2304 with private issue files, review rows and a ledger."""

from __future__ import annotations

from contextlib import chdir, redirect_stderr
from io import StringIO
import json
import os
import shutil
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from typing import override
import unittest
from unittest.mock import patch

from scripts.lib import atomic_file
from scripts.message import session_send
from scripts.production import change_move, change_review, investigation, list_records, obsolete_records as archive, record_store, staff, the_list
from scripts.production.list_destination import ListDestination
from scripts.production.staff_rows_test_support import OTHER
from scripts.review_links import change_page, list_page, settings_page
from scripts.review_links.list_page_test_support import ListPageFixture, MORTY


class ObsoleteRecordsTests(unittest.TestCase):
    root: Path = Path()
    folder: Path = Path()
    table: Path = Path()
    plan: Path = Path()
    sources: list[tuple[str, str, str]] = []

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.root / "rust/hanadocs/issues"
        self.folder.mkdir(parents=True)
        self.table = self.folder.parent / "change-review/change-review - linus.md"
        self.table.parent.mkdir()
        self.plan = self.root / "plan.json"
        config = self.root / ".claude/config"
        config.mkdir(parents=True)
        _ = (config / "console.conf").write_text(f"page.list.owner={OTHER.id}\n")
        staff = self.root / "staff.json"
        _ = staff.write_text(json.dumps({"schema": 1, "rows": [OTHER.to_json()]}))
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root), "SHOWRUNNER_STATE_DIR": str(self.root / "state"),
            "REVIEW_LINKS_ROOT": str(self.root / "reviews"), "STAFF_FILE": str(staff), "CONF_DIR": str(config),
        }))
        _ = self.enterContext(patch.object(archive, "EXPECTED", dict(zip(archive.Group, (1, 1, 2, 6, 1), strict=True))))
        _ = self.enterContext(patch.object(archive, "APPROVED_CHANGES", {"linus/C31"}))
        self.sources = []
        self.proposal("P570", "built")
        self.proposal("P571", "built", day=2)
        self.proposal("P473", "merged into P570.md")
        self.proposal("P800", "Decline all")
        for identity in archive.INCOMPLETE:
            self.proposal(identity, "merged into P570.md", findings=["unrecorded"])
        for number in range(7):
            self.proposal(f"P{700 + number}", "merged into P570.md")
        for number, identity in enumerate(sorted(archive.DUPLICATES)):
            names = f"[[P{700 + number}]]" + (" and [[P706]]" if number == 0 else "")
            findings = [self.move(f"P{700 + number}", "P570") for _ in range(2 if number < 3 else 1)]
            self.proposal(identity, f"duplicate of {names} findings {' '.join(findings)}")
        for number, targets in enumerate((("P570",), ("P571",), ("P570", "P571"), ("P570", "P570", "P571"))):
            identity = f"P{900 + number}"
            self.proposal(identity, "merged into " + ", ".join(t + ".md" for t in targets),
                          findings=[self.move(identity, t) for t in targets])
        db = self.root / ".local/state/style/cargo-liner/ledger.sqlite"
        db.parent.mkdir(parents=True)
        connection = sqlite3.connect(db)
        self.addCleanup(connection.close)
        with connection:
            _ = connection.execute("CREATE TABLE held_findings(finding_id, proposal, moved_from)")
            _ = connection.executemany("INSERT INTO held_findings VALUES(?,?,?)", self.sources)
        _ = self.table.write_text(
            "## To review\n\n| # | Change |\n| --- | --- |\n\n## Reviewed\n\n"
            + "| # | Change | Verdict | Date | Merged |\n| --- | --- | --- | --- | --- |\n"
            + "| C31 | Repeat | duplicate of C34 | 2026-01-03 | |\n"
            + "| C34 | Original | works | 2026-01-03 | 2026-01-01 |\n"
            + "| C77 | Other | duplicate of C34 | 2026-01-03 | |\n"
            + "".join(f"| C{n} | Keep | obsolete | 2026-01-03 | |\n" for n in range(1, 30)))
        dest = archive.Destination(self.key("P570"), 1, OTHER.id, True, "Decision", "2026-01-01", "2026-01-03", OTHER.id)
        item = archive.closed_item(dest)
        # This decision already had a List item before the import.
        the_list.create_records(OTHER.id, [item])
        folder = investigation.folder(OTHER.id)
        folder.mkdir(parents=True, exist_ok=True)
        _ = (folder / "I1.md").write_text(
            f'---\nid: "I1"\nowner: "{OTHER.id}"\ntitle: "Old investigation"\nstate: "read"\n'
            + 'filed: "2026-02-01T08:00:00-05:00"\nanswered: "2026-02-01T16:00:00+00:00"\n'
            + 'read: "2026-02-02T00:00:00+00:00"\nquestion_length: "4"\n---\n\nWhy?\n\n## Answer\n\nDone.')
        _ = archive.run(self.plan, apply=False)

    def key(self, identity: str) -> str:
        return f"proposal/{self.folder}/{identity}.md"

    def proposal(self, identity: str, reason: str, *, day: int = 1, findings: list[str] | None = None) -> None:
        _ = (self.folder / f"{identity}.md").write_text(
            f"---\nproposal_id: {identity}\nstatus: closed\nreason: {reason}\n"
            + f"date_created: 2026-01-0{day}\ndate_closed: 2026-01-03\nstyle_findings:\n"
            + "".join(f"  - {finding}\n" for finding in findings or []) + "---\n")

    def move(self, source: str, target: str) -> str:
        finding = f"{len(self.sources):016x}"
        self.sources.append((finding, str(self.folder / f"{target}.md"), str(self.folder / f"{source}.md")))
        return finding

    def join_list(self, name: str, *keys: str, item: str = "L1") -> Path:
        path = self.root / f"{name}.tsv"
        _ = path.write_text("kind\tkey\titem\taction\treason\n"
                            + "".join(f"proposal\t{self.key(key)}\t{item}\tjoin\tEvidence\n" for key in keys))
        return path

    def interrupt_join(self, path: Path, stop: int) -> None:
        create = atomic_file.create_text_atomic
        save = the_list.save_item
        writes = 0

        def journal(target: Path, text: str) -> bool:
            created = create(target, text)
            if stop == 0:
                raise RuntimeError("interrupted")
            return created

        def publish(store: record_store.NumberedRecords, item: list_records.ListItem,
                    *, previous_producer: staff.StaffId | None = None) -> None:
            nonlocal writes
            save(store, item, previous_producer=previous_producer)
            writes += 1
            if writes == stop:
                raise RuntimeError("interrupted")

        with (patch.object(atomic_file, "create_text_atomic", journal), patch.object(the_list, "save_item", publish),
              self.assertRaisesRegex(RuntimeError, "interrupted")):
            _ = archive.run_joins(path)

    def test_investigation_and_submission_open_the_saved_destination(self) -> None:
        request = f"r1-{'b' * 32}-investigation-{OTHER.id}"
        submission = json.dumps({"request_id": request, "request_digest": "b" * 64, "images": [], "evidence": {"kind": "none"}})
        report = investigation.folder(OTHER.id) / "I1.md"
        destination = ListDestination(OTHER.id, 1).encode()
        fields = f"list_destination: {json.dumps(destination)}\nreview_submission: {json.dumps(submission)}\n"
        _ = report.write_text(report.read_text().replace("id: ", fields + "id: ", 1))

        records = archive.old_records()
        key = f"investigation/{OTHER.id}/I1"
        for name in (key, f"submission/{key}/{request}"):
            with self.subTest(name=name):
                self.assertEqual(records.targets[name].item.id, "L1")
                self.assertEqual(records.sources[name].path, report)

    def test_join_recovery_and_undo(self) -> None:
        before = list_records.load(OTHER.id, "L1")
        request = f"r1-{'a' * 32}-investigation-{OTHER.id}"
        submission = json.dumps({"request_id": request, "request_digest": "a" * 64, "images": [], "evidence": {"kind": "none"}})
        report = investigation.folder(OTHER.id) / "I1.md"
        _ = report.write_text(report.read_text().replace("id: ", f"review_submission: {json.dumps(submission)}\nid: ", 1))
        records = archive.old_records()
        self.assertEqual(archive.destination_map(records), archive.destination_map(archive.old_records()))
        self.assertIn(f"proposal\t{self.key('P570')}\tL1", archive.destination_map(records))
        self.assertIn(f"investigation\tsubmission/investigation/{OTHER.id}/I1/{request}\tstored, read only\tclosed investigation\n",
                      archive.destination_map(records))
        for stop in (0, 1, 2):
            with (self.subTest(stop=stop), patch.object(session_send, "send_argv") as send,
                  patch.object(the_list, "notify_producer_assignment") as notify):
                path = self.join_list(f"stop{stop}", "P570", "P571", "P800")
                journal = path.with_name(path.name + ".recovery.json")
                self.assertEqual(archive.plan_joins(records, archive.joins(path)), 0)
                self.assertFalse(journal.exists())
                self.interrupt_join(path, stop)
                original = journal.read_bytes()
                with patch.object(the_list, "save_item", wraps=the_list.save_item) as saves:
                    self.assertEqual(archive.run_joins(path), 0)
                    self.assertEqual(archive.run_joins(path), 0)
                    self.assertEqual(saves.call_count, 2 - stop)
                    linked = list_records.load(OTHER.id, "L1")
                    self.assertEqual(linked.reviews, (*before.reviews, self.key("P571"), self.key("P800")))
                    saves.reset_mock()
                    self.assertEqual(archive.run_joins(path, undo=True), 0)
                    self.assertEqual(archive.run_joins(path, undo=True), 0)
                    self.assertEqual(saves.call_count, 2)
                restored = list_records.load(OTHER.id, "L1")
                self.assertEqual(restored.reviews, before.reviews)
                for item in (linked, restored):
                    self.assertEqual(item.state, list_records.ItemState.CLOSED)
                    self.assertEqual(item.closed, before.closed)
                    self.assertEqual(item.unread_at, list_records.NoTimestamp.UNSET)
                self.assertEqual(journal.read_bytes(), original)
                send.assert_not_called()
                notify.assert_not_called()
        self.assertEqual(archive.run_joins(path), 0)
        self.assertEqual(list_records.load(OTHER.id, "L1").reviews, linked.reviews)

    def test_join_scans_once_for_open_and_closed_items_and_skips_completed_work(self) -> None:
        item = the_list.add(OTHER.id, "Second", owner=OTHER.id, source="test", changes={})
        path = self.join_list("batch", "P571", "P800")
        with path.open("a") as plan:
            _ = plan.write(f"change\tlinus/C1\t{item.id}\tjoin\tEvidence\n")
        with patch.object(list_records, "scan_list_records", wraps=list_records.scan_list_records) as scan:
            self.assertEqual(archive.run_joins(path), 0)
            self.assertEqual(scan.call_count, 1)
            scan.reset_mock()
            self.assertEqual(archive.run_joins(path), 0)
            self.assertEqual(scan.call_count, 0)
            self.assertEqual(list_records.load(OTHER.id, item.id).reviews, ("linus/C1",))
            self.assertEqual(list_records.load(OTHER.id, "L1").reviews,
                             (self.key("P570"), self.key("P571"), self.key("P800")))
            self.assertEqual(archive.run_joins(path, undo=True), 0)
            self.assertEqual(scan.call_count, 0)

        recovery = self.join_list("resume", "P571", "P800", item=item.id)
        with recovery.open("a") as plan:
            _ = plan.write(f"proposal\t{self.key('P570')}\tL1\tjoin\tEvidence\n")
        self.interrupt_join(recovery, 0)
        holder = list_records.item_store(OTHER.id).path("L1")
        original = holder.read_text()
        _ = holder.write_text(original.replace('state: "Closed"', 'state: "Broken"'))
        with patch.object(list_records, "scan_list_records", wraps=list_records.scan_list_records) as scan:
            with self.assertRaisesRegex(list_records.IncompleteListScan, f"{OTHER.id}/L1"):
                _ = archive.run_joins(recovery)
            self.assertEqual(scan.call_count, 1)
        self.assertEqual(list_records.load(OTHER.id, item.id).reviews, ())
        _ = holder.write_text(original)
        self.assertEqual(archive.run_joins(recovery), 0)
        self.assertEqual(list_records.load(OTHER.id, item.id).reviews, (self.key("P571"), self.key("P800")))

    def test_join_refuses_a_damaged_duplicate_before_it_selects_a_keeper(self) -> None:
        path = self.join_list("duplicate")
        with path.open("a") as plan:
            _ = plan.write("change\tlinus/C1\tL1\tjoin\tEvidence\n")
        target = list_records.item_store(OTHER.id).path("L1")
        duplicate = list_records.item_store(MORTY.id).path("L1")
        duplicate.parent.mkdir(parents=True, exist_ok=True)
        original = target.read_text()
        _ = duplicate.write_text(original)
        _ = target.write_text(original.replace('state: "Closed"', 'state: "Broken"'))
        with self.assertRaisesRegex(list_records.IncompleteListScan, f"{OTHER.id}/L1"):
            _ = archive.run_joins(path)
        self.assertEqual(duplicate.read_text(), original)
        self.assertFalse(path.with_name(path.name + ".recovery.json").exists())
        duplicate.unlink()
        _ = target.write_text(original)
        self.assertEqual(archive.run_joins(path), 0)
        self.assertIn("linus/C1", list_records.load(OTHER.id, "L1").reviews)

    def test_join_keeps_another_items_link_and_continues(self) -> None:
        item = the_list.add(OTHER.id, "Second", owner=OTHER.id, source="test", changes={})
        path = self.join_list("conflict", "P571", "P570", "P800", item=item.id)
        with redirect_stderr(StringIO()) as errors:
            self.assertEqual(archive.run_joins(path), 1)
        self.assertIn(f"{item.id}: another List item already holds {self.key('P570')}", errors.getvalue())
        self.assertEqual(list_records.load(OTHER.id, "L1").reviews, (self.key("P570"),))
        self.assertEqual(list_records.load(OTHER.id, item.id).reviews, (self.key("P571"), self.key("P800")))

    def test_join_checks_new_holders_only_within_the_original_lock(self) -> None:
        item = the_list.add(OTHER.id, "Second", owner=OTHER.id, source="test", changes={})
        keys = ("linus/C1", "linus/C2")
        with the_list.LockedReviewLinks.hold((*keys, self.key("P571"))) as links:
            _ = the_list.link(OTHER.id, "L1", keys[:1], source=archive.JOIN_SOURCE, keep_unread=True, review_links=links)
            with self.assertRaisesRegex(list_records.ListError, "another List item already holds linus/C1"):
                _ = the_list.link(OTHER.id, item.id, keys[:1], source=archive.JOIN_SOURCE, keep_unread=True, review_links=links)
            proposal = (self.key("P571"),)
            with (patch.object(the_list, "_record_handoffs", side_effect=OSError("handoff failed")),
                  self.assertRaisesRegex(OSError, "handoff failed")):
                _ = the_list.link(OTHER.id, "L1", proposal, source=archive.JOIN_SOURCE, review_links=links)
            self.assertIn(proposal[0], list_records.load(OTHER.id, "L1").reviews)
            with self.assertRaisesRegex(list_records.ListError, "another List item already holds"):
                _ = the_list.link(OTHER.id, item.id, proposal, source=archive.JOIN_SOURCE, review_links=links)
            _ = the_list.link(OTHER.id, "L1", proposal, source=archive.JOIN_SOURCE, review_links=links)
        _ = the_list.link(OTHER.id, "L1", keys[1:], source="person")
        with self.assertRaisesRegex(RuntimeError, "original List destination lock"):
            _ = the_list.link(OTHER.id, item.id, keys[1:], source=archive.JOIN_SOURCE, keep_unread=True, review_links=links)
        self.assertEqual(list_records.load(OTHER.id, item.id), item)

    def test_join_refuses_changed_records(self) -> None:
        bad = self.join_list("bad", "P571", "missing")
        self.assertEqual(archive.run_joins(bad), 1)
        self.assertFalse(bad.with_name(bad.name + ".recovery.json").exists())
        self.assertNotIn(self.key("P571"), list_records.load(OTHER.id, "L1").reviews)

        item = the_list.add(OTHER.id, "Second", owner=OTHER.id, source="test", changes={})
        path = self.join_list("changes", "P571", "P800", item=item.id)
        self.interrupt_join(path, 0)
        source = self.folder / "P571.md"
        original = source.read_bytes()
        self.proposal("P571", "Changed")
        self.assertEqual(archive.run_joins(path), 1)
        self.assertEqual(list_records.load(OTHER.id, item.id).reviews, (self.key("P800"),))
        _ = source.write_bytes(original)
        _ = shutil.copyfile(Path(__file__).resolve().parents[2] / "config/the_list.conf",
                            self.root / ".claude/config/the_list.conf")
        tagged = the_list.add_tag(OTHER.id, item.id, list_records.Tag("retain"), source="person")
        self.assertEqual(archive.run_joins(path), 0)
        joined = list_records.load(OTHER.id, item.id)
        self.assertEqual(joined.reviews, (self.key("P800"), self.key("P571")))
        self.assertEqual(joined.tags, tagged.tags)
        self.assertEqual(archive.run_joins(path, undo=True), 0)
        restored = list_records.load(OTHER.id, item.id)
        self.assertEqual((restored.tags, restored.unread_since, restored.reviews), (tagged.tags, tagged.unread_since, ()))
        self.assertEqual(archive.run_joins(path), 0)
        removed = the_list.unlink(OTHER.id, item.id, [self.key("P571")], source="person")
        self.assertEqual(archive.run_joins(path), 1)
        self.assertEqual(list_records.load(OTHER.id, item.id), removed)
        _ = the_list.link(OTHER.id, item.id, [self.key("P571")], source="person")
        self.assertEqual(archive.run_joins(path, undo=True), 0)
        self.assertEqual(list_records.load(OTHER.id, item.id).reviews, (self.key("P571"),))

        _ = the_list.link(OTHER.id, item.id, [self.key("P800")], source="person")
        removed = the_list.unlink(OTHER.id, item.id, [self.key("P800")], source="person")
        self.assertEqual(archive.run_joins(path), 1)
        self.assertEqual(list_records.load(OTHER.id, item.id), removed)

    def test_plan_selects_only_the_five_groups_and_keeps_protected_records(self) -> None:
        rows = archive.read_plan(self.plan)
        by_id = {row.identity: row for row in rows}
        self.assertEqual(set(by_id), {"P900", "P901", "P902", "P903", "linus/C31", *archive.DUPLICATES})
        self.assertEqual(by_id["P902"].destination.key, self.key("P571"))
        self.assertEqual(by_id["P903"].destination.key, self.key("P570"))
        self.assertEqual(by_id["P900"].group, archive.Group.LINKED)
        self.assertEqual(by_id["P901"].group, archive.Group.NEW)
        self.assertTrue(all(Path(row.file).exists() for row in rows))
        self.assertEqual(len(the_list.change_item_records()), 1)
        self.assertIn("linus/C29", self.plan.read_text())
        self.assertIn("P473", self.plan.read_text())

    def test_failed_link_check_stops_before_delete_and_resume_keeps_closed_items(self) -> None:
        rows = archive.read_plan(self.plan)
        second = rows[1]
        verify = archive.verify

        def stop(entry: archive.Removal) -> None:
            verify(entry)
            self.assertTrue(Path(entry.file).is_file())
            if entry == second:
                raise ValueError("stop after link")

        with patch.object(archive, "verify", side_effect=stop), self.assertRaisesRegex(ValueError, "stop after link"):
            _ = archive.run(self.plan, apply=True)
        self.assertTrue(all(Path(row.file).exists() for row in rows))
        self.assertEqual(archive.run(self.plan, apply=True), len(rows))
        items = the_list.change_item_records()
        self.assertEqual(len(items), 54)
        for row in items.values():
            self.assertIs(row.item.state, list_records.ItemState.CLOSED)
            self.assertIs(row.item.unread_at, list_records.NoTimestamp.UNSET)
            self.assertFalse(row.item.marks)
        self.assertEqual(str(items[f"L{second.destination.number}"].item.opened)[:10], "2026-01-02")
        self.assertEqual(str(items[f"L{second.destination.number}"].item.closed)[:10], "2026-01-03")
        self.assertEqual(self.table.read_text().count("obsolete"), 29)
        self.assertNotIn("| C31 |", self.table.read_text())
        self.assertIn("| C34 |", self.table.read_text())
        self.assertIn("| C77 |", self.table.read_text())
        for identity in (*archive.INCOMPLETE, "P473", "P570", "P571", "P800", *(f"P{n}" for n in range(700, 707))):
            self.assertTrue((self.folder / f"{identity}.md").exists())
        self.assertEqual(archive.run(self.plan, apply=True), 0)
        self.assertEqual(the_list.change_item_records(), items)

    def test_apply_resumes_partial_links_after_a_new_pending_change(self) -> None:
        rows = archive.read_plan(self.plan)
        _ = archive.run(self.plan, apply=True, import_only=True)
        first = rows[0]
        dest = first.destination
        _ = the_list.link(dest.keeper, f"L{dest.number}", [first.key], source=archive.SOURCE)
        pending = "| C78 | New work |"
        _ = self.table.write_text(self.table.read_text().replace("\n\n## Reviewed", f"\n{pending}\n\n## Reviewed"))
        self.assertEqual(archive.run(self.plan, apply=True), len(rows))
        self.assertIn(pending, self.table.read_text())

    def test_apply_refuses_a_changed_removal_before_any_write(self) -> None:
        changed = self.table.read_text().replace("| C31 | Repeat |", "| C31 | Revised |")
        _ = self.table.write_text(changed)
        with self.assertRaisesRegex(ValueError, "The sources differ from the saved plan"):
            _ = archive.run(self.plan, apply=True)
        self.assertEqual(self.table.read_text(), changed)
        self.assertEqual(len(the_list.change_item_records()), 1)
        self.assertTrue(all(Path(row.file).exists() for row in archive.read_plan(self.plan)))

    def test_count_change_refuses_before_any_link(self) -> None:
        self.proposal("P900", "Decline all")
        with self.assertRaisesRegex(ValueError, "one decision with an item: expected 1, got 0"):
            _ = archive.run(self.plan, apply=True)
        self.assertEqual(list_records.load(OTHER.id, "L1").reviews, (self.key("P570"),))
        self.assertTrue(all(Path(row.file).exists() for row in archive.read_plan(self.plan)))

    def test_import_reserves_one_batch_in_date_order_and_makes_no_notices(self) -> None:
        reserve = the_list.reserve_change_backfill_numbers
        with (patch.object(the_list, "reserve_change_backfill_numbers", wraps=reserve) as batch,
              patch.object(the_list, "report_route") as route,
              patch.object(the_list, "notify_producer_assignment") as notify,
              patch.object(session_send, "send_argv") as send):
            _ = archive.run(self.plan, apply=True, import_only=True)
            _ = archive.run(self.plan, apply=True, import_only=True)
            batch.assert_called_once()
            route.assert_not_called()
            notify.assert_not_called()
            send.assert_not_called()
        self.assertTrue(all(Path(row.file).exists() for row in archive.read_plan(self.plan)))
        items = sorted((row.item for row in the_list.change_item_records().values() if row.item.number > 1),
                       key=lambda item: item.number)
        self.assertEqual([item.number for item in items], list(range(2, 2 + len(items))))
        self.assertEqual([item.opened for item in items], sorted(item.opened for item in items))
        report = investigation.load(OTHER.id, "I1")
        self.assertEqual(items[-1].reviews, (investigation.investigation_record_key(report),))
        self.assertEqual(items[-1].opened, archive.instant(report.filed))
        self.assertEqual(items[-1].closed, archive.instant(report.read))
        for item in items:
            self.assertIs(item.state, list_records.ItemState.CLOSED)
            self.assertFalse(item.marks)
            self.assertFalse(list_records.unread_answer_ids(item))
            self.assertIs(item.unread_since, list_records.NoTimestamp.UNSET)
            self.assertFalse(the_list.late_reason(item, the_list.now()))
            self.assertFalse(the_list.question_late(item, OTHER.id))

    def test_studio_hides_imports_until_closed_items_are_visible(self) -> None:
        _ = archive.run(self.plan, apply=True, import_only=True)
        self.assertEqual(list_page.records(), [])
        titles = {row.item.title for row in list_page.records(include_closed=True)}
        self.assertTrue({"Original", "P571", "Old investigation"} <= titles)
        self.assertNotIn("Repeat", titles)

    def test_interrupted_batch_resumes_with_the_reserved_numbers(self) -> None:
        with patch.object(the_list, "save_item", side_effect=OSError("stop")), self.assertRaises(OSError):
            _ = archive.run(self.plan, apply=True)
        store = list_records.item_store(OTHER.id)
        following = store.next_number()
        _ = archive.run(self.plan, apply=True)
        self.assertEqual(store.next_number(), following)
        self.assertEqual(len(the_list.change_item_records()), following - 1)

    def test_apply_skips_a_number_taken_after_the_plan(self) -> None:
        planned = archive.read_plan(self.plan)
        preview = self.plan.read_bytes()
        taken = the_list.add(OTHER.id, "Later filing", owner=OTHER.id, source="morty", changes={})
        self.assertEqual(taken.id, "L2")
        self.assertEqual(archive.run(self.plan, apply=True), len(planned))
        self.assertEqual(list_records.load(OTHER.id, taken.id), taken)
        saved = the_list.change_item_records()
        self.assertEqual(min(row.item.number for row in saved.values() if row.item.number > 2), 3)
        for entry in planned:
            dest = entry.destination
            item = saved[f"L{dest.number + int(dest.create)}"].item
            self.assertIn(dest.key, item.reviews)
            self.assertIn(entry.key, item.reviews)
        self.assertEqual(self.plan.read_bytes(), preview)
        self.assertEqual(archive.run(self.plan, apply=True), 0)
        self.assertEqual(the_list.change_item_records(), saved)

    def test_import_shows_investigation_question_and_answer(self) -> None:
        report = investigation.load(OTHER.id, "I1")
        body = list_page.import_details(5582, [investigation.investigation_record_key(report)])
        self.assertNotIn("I1", body)
        for text in ("<h3>List 5582</h3>", "Question", "Why?", "Answer", "Done."):
            self.assertIn(text, body)

    def test_import_hides_proposal_comments(self) -> None:
        path = self.folder / "P570.md"
        _ = path.write_text(path.read_text() + "Before\n<!-- style-decision:start -->\nKeep this.\n<!-- note\nhidden -->")
        body = list_page.import_details(3560, [self.key("P570")])
        for text in ("<h3>List 3560</h3>", "Before", "Keep this.", "built", "2026-01-03"):
            self.assertIn(text, body)
        for text in ("P570", "style-decision", "hidden", "&lt;!--"):
            self.assertNotIn(text, body)

    def test_withdrawn_destinations(self) -> None:
        linked = the_list.add(OTHER.id, "Keep the link", owner=OTHER.id, source="test", changes={})
        _ = the_list.link(OTHER.id, linked.id, ("linus/C91", "linus/C92"), source="test")
        repo = self.root / "merge"
        repo.mkdir()
        environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        for role in ("AUTHOR", "COMMITTER"):
            environment.update({f"GIT_{role}_NAME": "Writer", f"GIT_{role}_EMAIL": "writer@example.invalid",
                                f"GIT_{role}_DATE": "2026-11-12T10:00:00Z"})

        def git(*args: str) -> str:
            return subprocess.run(["git", *args], input="", text=True, check=True, capture_output=True).stdout.strip()

        with chdir(repo), patch.dict(os.environ, environment, clear=True):
            _ = git("init", "--bare")
            tree = git("mktree")
            first = git("commit-tree", tree, "-m", "Main", "-m", f"Change-Review-Item: {linked.id}")
            second = git("commit-tree", tree, "-m", "Update", "-m", "Change-Review-Item: L1")
            merge = git("commit-tree", tree, "-p", first, "-p", second, "-m", "Merge the update")[:8]
            _ = self.table.write_text(
                "## To review\n\n| # | Change |\n| --- | --- |\n\n## Reviewed\n\n"
                + "| # | Change | Verdict | Date | Merged | Item |\n| --- | --- | --- | --- | --- | --- |\n"
                + "| C91 | Use the cell | withdrawn | 2026-11-13 | | L1 |\n"
                + f"| C92 | Use the link | withdrawn | 2026-11-13 | 2026-11-12 · {merge} | |\n"
                + f"| C93 | Use the merge | withdrawn | 2026-11-13 | 2026-11-12 · {merge} | |\n"
                + "| C94 | Keep the row | withdrawn | 2026-11-13 | | |\n"
                + "| C95 | Cannot read the merge | withdrawn | 2026-11-13 | 2026-11-12 · deadbeef | |\n"
                + "| C96 | Cannot find the item | withdrawn | 2026-11-13 | | L999 |\n")
        with patch.dict(os.environ, environment, clear=True), patch.object(change_move, "commands_repo", return_value=repo):
            records = archive.old_records()
        for key, expected in (("linus/C91", "L1"), ("linus/C92", linked.id), ("linus/C93", "L1")):
            with self.subTest(key=key):
                self.assertEqual(records.targets[key].item.id, expected)
                self.assertFalse(records.sources[key].stored)
        self.assertTrue(records.sources["linus/C94"].stored)
        self.assertNotIn("linus/C94", records.targets)
        for key in ("linus/C95", "linus/C96"):
            with self.subTest(key=key):
                self.assertFalse(records.sources[key].stored)
                self.assertNotIn(key, records.targets)

    def test_import_shows_hana_a_and_d_changes(self) -> None:
        path = self.table.with_name("change-review - hana.md")
        _ = path.write_text(self.table.read_text().replace("C34 | Original", "A1 | First")
                            .replace("C77 | Other", "D4 | Last"))
        with patch.dict(os.environ, {"CHANGE_REVIEW_DIR": str(path.parent)}):
            for key, words in (("hana/A1", "First"), ("hana/D4", "Last")):
                with self.subTest(key=key):
                    self.assertIn(words, list_page.import_details(5, [key]))

    def test_import_shows_only_live_records(self) -> None:
        for name in ("P570", "P900"):
            path = self.folder / (name + ".md")
            _ = path.write_text(path.read_text() + f"Body of {name}.\n")
        plan = self.root / "with-text.json"
        _ = archive.run(plan, apply=False)
        _ = archive.run(plan, apply=True)
        self.assertFalse((self.folder / "P900.md").exists())
        first = list_records.load(OTHER.id, "L1")
        body = list_page.import_details(first.number, first.reviews)
        self.assertIn("Body of P570.", body)
        self.assertNotIn("Body of P900.", body)
        self.assertEqual(list_page.import_verdict([self.key("P900")]), "")
        change = next(row for row in archive.read_plan(plan) if row.key == "linus/C31")
        linked = list_records.load(OTHER.id, f"L{change.destination.number}")
        with patch.dict(os.environ, {"CHANGE_REVIEW_DIR": str(self.table.parent)}):
            body = list_page.import_details(linked.number, linked.reviews)
        self.assertNotIn("duplicate of C34", body)
        self.assertIn("Original", body)


class ImportPageTests(ListPageFixture):
    def test_imported_bug_shows_the_report_without_empty_fields(self) -> None:
        folder = investigation.folder(MORTY.id)
        folder.mkdir(parents=True, exist_ok=True)
        _ = (folder / "I2.md").write_text(
            f'---\nid: "I2"\nowner: "{MORTY.id}"\ntitle: "Old bug"\nstate: "read"\nkind: "bug"\n'
            + 'filed: "2026-01-01T00:00:00Z"\nanswered: "2026-01-02T00:00:00Z"\n'
            + 'read: "2026-01-03T00:00:00Z"\nquestion_length: "4"\n---\n\nWhy?\n\n## Answer\n\nFixed.')
        item = archive.closed_item(archive.Destination(f"investigation/{MORTY.id}/I2", 1, MORTY.id, True,
                                                       "Old bug", "2026-01-01", "2026-01-03", MORTY.id,
                                                       list_records.ItemType.BUG))
        root = self.root / "reviews"
        body = list_page.render_item_detail(root, list_page.ListRecord(MORTY.id, item),
                                            status=change_page.DeliveryStatus(root), review_records={})
        for text in (b"Why?", b"Fixed."):
            self.assertIn(text, body)
        for text in (b"No description yet", b"No change:", b"no change was recorded"):
            self.assertNotIn(text, body)

    def test_imported_change_uses_stored_owner_when_staff_row_is_gone(self) -> None:
        owner = staff.StaffId("11111111-1111-4111-8111-111111111111")
        item = archive.closed_item(archive.Destination("cargo-liner/C176", 1, MORTY.id, True,
                                                       "Old change", "2026-01-01", "2026-01-03", owner))
        root = self.root / "reviews"
        body = list_page.render_item_detail(root, list_page.ListRecord(MORTY.id, item),
                                            status=change_page.DeliveryStatus(root), review_records={})
        self.assertIn(b'data-owner-name="cargo-liner"', body)
        self.assertIn(b"<dd>cargo-liner</dd>", body)
        self.assertIn(b'class="sequence-owner" title="Owner">cargo-liner</span>', body)
        self.assertNotIn(b"Name unavailable", body)

    @unittest.skipUnless(shutil.which("google-chrome"), "Chrome is required for browser checks")
    def test_fragment_reads_one_item_without_loading_closed_rows(self) -> None:
        _ = self.add("Current work", number=1)
        with the_list.locked_store(MORTY.id) as locked:
            number, = the_list.reserve_change_backfill_numbers(MORTY.id, 1, {"L1"})
            item = archive.closed_item(archive.Destination("linus/C1", number, MORTY.id, True, "Saved work",
                                                         "2026-01-01", "2026-01-03", MORTY.id))
            the_list.save_item(locked.records(), item)
            the_list.index_closed_imports(MORTY.id, [item.id])
        with patch.object(settings_page, "studio_shows_closed", return_value=False), self.studio_review_server() as origin:
            self.open_studio_review_fixture(origin, f"#item={MORTY.id}%2FL2&reveal=1")
            self.studio_review_check("""
 await until(()=>row(2) && recordIsOpen(row(2)) && recordDetails(row(2))?.querySelector('.list-panel'));
 const reads=performance.getEntriesByType('resource').map(r=>new URL(r.name).searchParams);
 check(reads.filter(q=>q.has('detail')).length===1,'The old link requests one detail.');
 check(!reads.some(q=>q.has('closed-rows')),'The old link leaves the other Closed rows on the server.');
""")

    def test_old_link_shows_one_change_without_growing_the_first_page(self) -> None:
        _ = self.add("Current work", number=1)
        root = self.root / "reviews"
        _ = self.enterContext(patch.object(settings_page, "studio_shows_closed", return_value=False))

        def render(query: str = "") -> bytes:
            return list_page.render(root, rows_from=list_page.StudioRows.PUBLISHED, include_counts=False, query=query)

        before = render()
        table = self.root / "change-reviews/change-review - linus.md"
        table.parent.mkdir(exist_ok=True)
        _ = table.write_text("## To review\n\n| # | Change |\n| --- | --- |\n\n## Reviewed\n\n"
                             + "| # | Change | Verdict | Date | How to check | Item |\n"
                             + "| --- | --- | --- | --- | --- | --- |\n"
                             + "| C1 | Earlier change | Works well | 2026-01-03 | Try the switch | |\n"
                             + "| C10 | Unrelated change | Failed | 2026-01-04 | | |\n")
        items = [archive.closed_item(archive.Destination(f"linus/C{key}", number, MORTY.id, True, title,
                                                       "2026-01-01", "2026-01-03", MORTY.id))
                 for key, number, title in ((1, 2, "Saved work"), (10, 3, "Other import"))]
        with the_list.locked_store(MORTY.id) as locked:
            numbers = the_list.reserve_change_backfill_numbers(MORTY.id, len(items), {"L1"})
            self.assertEqual(list(numbers), [2, 3])
            for item in items:
                the_list.save_item(locked.records(), item)
            the_list.index_closed_imports(MORTY.id, [item.id for item in items])
        first = render()
        self.assertEqual(len(first), len(before))
        self.assertNotIn(b"data-closed-imports", first)
        linked = render(f"item={MORTY.id}/L2&reveal=1")
        self.assertIn(b"Works well", linked)
        self.assertNotIn(b"Other import", linked)
        detail = list_page.render_item_detail(root, list_page.ListRecord(MORTY.id, items[0]),
                                              status=change_page.DeliveryStatus(root), review_records={})
        # The review is on the item itself, so its number is no link.
        self.assertIn(b"Linked reviews: List 2", detail)
        self.assertNotIn(b"linus/C1", detail.split(b"data-list-review-keys=", 1)[0])
        for text in (b"<h3>List 2</h3>", b"Earlier change", b"Try the switch", b"Works well", b"2026-01-03"):
            self.assertIn(text, detail)
        for text in (b"Unrelated change", b"No description yet", b"No change:", b"Linked review status unavailable"):
            self.assertNotIn(text, detail)

        with patch.object(change_review, "review_snapshot", wraps=change_review.review_snapshot) as read:
            rows = list_page.render_closed_rows(root)
        self.assertEqual(read.call_count, 1)
        self.assertIn(b"<small>Works well</small>", rows)
        self.assertIn(b"<small>Failed</small>", rows)

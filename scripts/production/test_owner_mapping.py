"""Check the review of each owner's work before the move to the List."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from scripts.agents import remote
from scripts.lib import file_lock, unit_runs
from scripts.list_stop import admission
from scripts.production import list_records, owner_mapping, staff, the_list, unit_queue, unit_queue_map
from scripts.production.list_records import ItemState
from scripts.production.owner_mapping import (
    Action, AddOnKeep, AddToPlan, Answer, Drop, Entry, FoundQuestion, Keep, ListFacts, MakePlan,
    NateApproval, NewItem, NewProposal, NotMoved, NotReviewed, RemovalQuestion, Result, Review, Reviewed, Source,
    StyleTeamItem, UseItem, Wait, classify,
)
from scripts.production.staff_test_support import fixture_list_producer, fixture_member, isolated_staff_file


UNREVIEWED = NotReviewed.NOT_REVIEWED
PLAN = Entry("plan-00000001", Source.PLAN, Path("mail.md"), 1, "Mail")
FIRST = Entry("phase-00000001", Source.PHASE, PLAN.path, 1, "Send mail", phase="1", plan=PLAN.key)
SECOND = replace(FIRST, key="phase-00000002", order=2, words="Read mail", phase="2", after="1")
QUEUE = Entry("queue-00000001", Source.QUEUE, Path("queue.json"), 1, "Check delivery")
NEXT = Entry("next-00000001", Source.NEXT, Path("mail-next.md"), 1, "Show receipts")
ADD_ON = Entry("add-on-00000001", Source.ADD_ON, Path("next_items_pending.md"), 1, "Change the inbox")
QUEUED = NewItem(ItemState.QUEUED, Wait(), "")


class OwnerMappingTests(unittest.TestCase):
    def test_queue_and_plan_results(self) -> None:
        approval = "May the team send mail?"
        link = Wait(items=(14,))
        phase = Wait(entries=(FIRST.key,))
        words = Wait(words="After release")
        named = replace(QUEUE, words="L12 Check delivery", after="L14")
        cases: list[tuple[Entry, Review, Wait, Result]] = [
            (named, UNREVIEWED, link, UNREVIEWED),
            (named, Drop("Already sent."), link, NotMoved("Already sent.")),
            (named, Keep(), link, UseItem(12, link, False, "")),
            (named, Keep(item=8, proof=True, approval=approval), link, UseItem(8, link, True, approval)),
            (QUEUE, Keep(), Wait(), QUEUED),
            (replace(QUEUE, after="mail/1"), Keep(), phase, NewItem(ItemState.QUEUED, phase, "")),
            (replace(QUEUE, after="release"), Keep(approval=approval), words, NewItem(ItemState.QUEUED, words, approval)),
            (NEXT, UNREVIEWED, Wait(), UNREVIEWED),
            (NEXT, Keep(), Wait(), NewProposal()),
            (replace(NEXT, done=True), UNREVIEWED, Wait(), NotMoved("Done in the old file.")),
        ]
        for entry, review, wait, expected in cases:
            with self.subTest(entry=entry, review=review):
                facts = ListFacts({named.key: 12} if entry == named else {}, {entry.key: wait})
                context = (Reviewed(PLAN, Keep()), Reviewed(FIRST, UNREVIEWED)) if wait.entries else ()
                results = classify((*context, Reviewed(entry, review)), facts)
                self.assertEqual(results[entry.key], expected)

        plans: list[tuple[Review, Review, Review, Result, Result, Result]] = [
            (UNREVIEWED, Keep(), UNREVIEWED, UNREVIEWED, UNREVIEWED, UNREVIEWED),
            (Drop("Retired."), UNREVIEWED, Keep(), NotMoved("Retired."), NotMoved("Retired."), NotMoved("Retired.")),
            (Keep(), UNREVIEWED, Keep(working=True), MakePlan(None, (FIRST.key, SECOND.key)),
             QUEUED, NewItem(ItemState.WORKING, phase, "")),
            (Keep(item=9), Keep(item=7), Drop("Obsolete."), MakePlan(9, (FIRST.key,)),
             UseItem(7, Wait(), False, ""), NotMoved("Obsolete.")),
        ]
        for plan, first, second, container, start, end in plans:
            with self.subTest(plan=plan):
                reviewed = (Reviewed(PLAN, plan), Reviewed(FIRST, first), Reviewed(SECOND, second))
                self.assertEqual(classify(reviewed, ListFacts({}, {SECOND.key: phase})),
                                 {PLAN.key: container, FIRST.key: start, SECOND.key: end})

        root, keeper, unit = self.owner_files()
        item = the_list.add(keeper, "Send", owner=unit.id, source="nate", changes={})
        queue = unit_queue.state_path(unit.id)
        _ = queue.write_text(json.dumps([{"text": "Copy\n  mail", "after": f"{unit.name}/2"},
                                         {"text": "Check", "after": f"{unit.name}/5"},
                                         {"text": "Publish", "after": f"{unit.name}/6"}]))
        runs = unit_runs.history_root() / "runs"
        runs.mkdir(parents=True)
        for when, name in enumerate(("Archive", "Recent"), 1):
            path = root / f"{name}.md"
            _ = path.write_text(f"# {name}\n### Phase 2 — Send {name}  · status: todo\n"
                                + f"### Phase 6 — Old {name}  · status: todo\n")
            event = {"event_type": "run_started", unit_runs.OWNER_FIELD: unit.id, "run_started_at": when,
                     "working_dir": str(root), "plan_doc": path.name}
            _ = (runs / f"{name}.jsonl").write_text(json.dumps(event) + "\n")
        live = root / "live.md"
        unit = replace(unit, doc=staff.LiveDoc(remote.local_machine(), live))
        _ = live.write_text("# Live\n### Phase 2 — Send Live  · status: todo\n"
                            + "### Phase 3 — Read  · status: todo\n**Depends on:** 2, 3, 2\n"
                            + "**Waits for:** approval (approval is met: yes).\n"
                            + "### Phase 6 — Ready  · status: done\n")
        past = root / "past.md"
        _ = past.write_text("# Past\n### Phase 5 — Done  · status: done\n")
        mapping = owner_mapping.make(unit, plans=(past,))
        keys = {row.entry.words: row.entry.key for row in mapping.reviewed}
        copy = keys["Copy\n  mail"]
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(owner_mapping.main(["mark", unit.id, copy, keys["Check"], keys["Live"],
                                                 keys["Recent"], keys["Archive"], keys["Publish"], "keep"]), 0)
        self.assertIn("Copy mail (after messaging/2)", output.getvalue())
        mapping = owner_mapping.load(unit.id)
        self.assertEqual(mapping.results[keys["Check"]], QUEUED)
        mapping = owner_mapping.mark(unit.id, keys["Old Recent"], Drop("Replaced."))
        self.assertEqual(mapping.results[keys["Publish"]], QUEUED)
        condition = "Waits for approval"
        read = next(row.entry for row in mapping.reviewed if row.entry.words == "Read")
        self.assertEqual(read.after, "2; Waits for approval")
        self.assertEqual(mapping.results[read.key], NewItem(ItemState.QUEUED,
                         Wait(entries=(keys["Send Live"],), words=condition), ""))
        for name, target in (("Live", "Send Live"), ("Send Recent", "Send Recent"), ("Archive", "Send Archive")):
            wait = Wait(entries=(keys[target],))
            self.assertEqual(mapping.results[copy], NewItem(ItemState.QUEUED, wait, ""))
            mapping = owner_mapping.mark(unit.id, keys[name], Drop("Retired."))
        self.assertEqual(mapping.results[copy], NewItem(ItemState.QUEUED, Wait(words="After messaging/2"), ""))
        mapping = owner_mapping.mark(unit.id, keys["Send Live"], Keep(item=item.number))
        self.assertEqual(mapping.results[copy], NewItem(ItemState.QUEUED, Wait(items=(item.number,)), ""))
        _ = owner_mapping.mark(unit.id, keys["Live"], Keep())
        mapping = owner_mapping.mark(unit.id, keys["Send Live"], Drop("Retired."))
        self.assertEqual(mapping.results[read.key], NewItem(ItemState.QUEUED, Wait(words=condition), ""))

    def test_add_on_results(self) -> None:
        base = tuple(Reviewed(entry, Keep()) for entry in (PLAN, FIRST, SECOND, QUEUE, NEXT))
        current = AddOnKeep(answer=Answer.CURRENT)
        remove = AddOnKeep(action=Action.REMOVE)
        reason = "yes: The reader needs a receipt."
        done = "The reader sees the receipt."
        cases: list[tuple[Review, Result]] = [
            (UNREVIEWED, UNREVIEWED),
            (Drop("No longer valid."), NotMoved("No longer valid.")),
            (AddOnKeep(answer=Answer.NEXT, same_as=QUEUE.key), NewProposal()),
            (replace(current, target=SECOND.key), AddToPlan(PLAN.key, SECOND.key)),
            (current, AddToPlan(PLAN.key, "")),
            (Keep(), FoundQuestion(None, "", "")),
            (AddOnKeep(ask_on=15, recommend=reason, done_when=done), FoundQuestion(15, reason, done)),
            (replace(remove, answer=Answer.REMOVE, target="L16"), RemovalQuestion(16)),
            (replace(remove, answer=Answer.KEEP, target=FIRST.key), NotMoved("The answer is keep.")),
            (replace(remove, target="L17", ask_on=17), RemovalQuestion(17)),
            (replace(remove, target="L17"), RemovalQuestion(17)),
            (replace(remove, target="next-00000005"), UNREVIEWED),
            (AddOnKeep(same_as="queue-00000005"), UNREVIEWED),
            (replace(current, target="phase-00000005"), UNREVIEWED),
            (replace(current, target="L17"), UNREVIEWED),
            (replace(remove, target=FIRST.key), RemovalQuestion(None)),
        ]
        facts = ListFacts({}, {})
        for review, expected in cases:
            with self.subTest(review=review):
                results = classify((*base, Reviewed(ADD_ON, review)), facts)
                self.assertEqual(results[ADD_ON.key], expected)
                self.assertEqual(results[FIRST.key], QUEUED)
        self.assertEqual(classify((Reviewed(ADD_ON, current),), facts), {ADD_ON.key: QUEUED})

        for target in ("L12", QUEUE.key, NEXT.key):
            with self.subTest(same_as=target):
                results = classify((*base, Reviewed(ADD_ON, AddOnKeep(same_as=target))), facts)
                result = results[ADD_ON.key]
                assert isinstance(result, NotMoved)
                self.assertIn(target, result.reason)
        for entry in (PLAN, SECOND, NEXT, QUEUE):
            with self.subTest(remove=entry.source):
                request = replace(remove, answer=Answer.REMOVE, target=entry.key)
                results = classify((*base, Reviewed(ADD_ON, request)), facts)
                self.assertEqual(results[entry.key], NotMoved(ADD_ON.words))
                self.assertIsInstance(results[ADD_ON.key], NotMoved)
                if entry == SECOND:
                    self.assertEqual(results[PLAN.key], MakePlan(None, (FIRST.key,)))
        for request in (replace(current, finished=True), replace(remove, answer=Answer.REMOVE, target=NEXT.key, finished=True)):
            with self.subTest(finished=request):
                results = classify((*base, Reviewed(ADD_ON, request)), facts)
                self.assertIsInstance(results[ADD_ON.key], NotMoved)
                self.assertEqual(results[NEXT.key], NewProposal())

        other = replace(PLAN, key="plan-00000002", words="Archive")
        line = replace(FIRST, key="phase-00000003", plan=other.key)
        for keep in (Keep(item=17), Keep()):
            reviewed = (*base, Reviewed(other, Keep()), Reviewed(line, keep),
                        Reviewed(ADD_ON, replace(current, target="L17")))
            named = {line.key: 17 if keep.item is None else 11}
            self.assertEqual(classify(reviewed, ListFacts(named, {}))[ADD_ON.key], AddToPlan(other.key, line.key))
        for target in (other.key, line.key):
            reviewed = (*base, Reviewed(other, Drop("Retired.")), Reviewed(line, Keep()),
                        Reviewed(ADD_ON, replace(current, target=target)))
            self.assertEqual(classify(reviewed, facts)[ADD_ON.key], UNREVIEWED)

    def test_style_team(self) -> None:
        reviewed = (Reviewed(PLAN, UNREVIEWED), Reviewed(FIRST, Keep(item=4)), Reviewed(SECOND, UNREVIEWED))
        ticket = NotMoved("The style list holds this ticket.")
        for number in (None, 18):
            with self.subTest(number=number):
                self.assertEqual(classify(reviewed, ListFacts({}, {}, style_plans=frozenset({PLAN.key}), style_item=number)),
                                 {PLAN.key: StyleTeamItem(number), FIRST.key: ticket, SECOND.key: ticket})

        root, _, unit = self.owner_files()
        folder = root / "docs/style-production/units"
        folder.mkdir(parents=True)
        _ = (folder / "names.md").write_text("# Names\n> **Standing:** style_plan.py\n")
        ordinary = root / "mail.md"
        _ = ordinary.write_text("# Mail\n### Phase 1 — Send  · status: todo\n")
        mapping = owner_mapping.make(unit, plans=(ordinary,))
        keys = {row.entry.words: row.entry.key for row in mapping.reviewed}
        saved = owner_mapping.mark(unit.id, keys["Mail"], Keep())
        self.assertEqual(saved.results[keys["Names"]], StyleTeamItem(None))
        self.assertEqual(saved.results[keys["Mail"]], MakePlan(None, (keys["Send"],)))
        self.assertEqual(saved.results[keys["Send"]], QUEUED)

    def owner_files(self) -> tuple[Path, staff.StaffId, staff.StaffRow]:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        environment = {"OWNER_MOVE_STATE_DIR": str(root / "maps"), "UNIT_QUEUE_STATE_DIR": str(root / "queues"),
                       "UNIT_HISTORY_DIR": str(root / "history")}
        _ = self.enterContext(isolated_staff_file(root / "staff.json", environment))
        self.enterContext(patch.dict(os.environ, environment))
        keeper = fixture_list_producer().id
        parent = fixture_member("showrunner", name="owner")
        unit = fixture_member("unit", name="messaging", parent=parent.id,
                              worktree=staff.PresentWorktree(remote.local_machine(), root))
        self.enterContext(patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": unit.current_session}))
        admission.prepare()
        unit_queue_map.state_root().mkdir()
        return root, keeper, unit

    def test_read_reuses_only_unique_phase_items(self) -> None:
        root, keeper, unit = self.owner_files()
        shared = the_list.add(keeper, "Mail", owner=unit.id, source="nate", changes={})
        other = the_list.add(keeper, "Archive", owner=unit.id, source="nate", changes={})
        _ = unit_queue.state_path(unit.id).write_text(json.dumps([shared.id]))
        plan = root / "mail.md"
        send = f"Item {shared.number} tools: send mail"
        read = f"Item {shared.number} tools: read mail"
        save = f"Item {other.number} archive mail"
        _ = plan.write_text(f"# Mail\n\n### Phase 1 — {send}  · status: todo\n\n"
                            + f"### Phase 2 — {read}  · status: todo\n\n"
                            + f"### Phase 3 — {save}  · status: todo\n")
        mapping = owner_mapping.make(unit, plans=(plan,))
        keys = {row.entry.words: row.entry.key for row in mapping.reviewed}
        _ = owner_mapping.mark(unit.id, keys["Mail"], Keep())
        mapping = owner_mapping.mark(unit.id, keys[shared.id], Keep())
        self.assertEqual(mapping.results[keys[send]], QUEUED)
        self.assertEqual(mapping.results[keys[read]], QUEUED)
        self.assertEqual(mapping.results[keys[save]], UseItem(other.number, Wait(), False, ""))
        self.assertEqual(mapping.results[keys[shared.id]], UseItem(shared.number, Wait(), False, ""))
        mapping = owner_mapping.mark(unit.id, keys[send], Keep(item=shared.number))
        self.assertEqual(mapping.results[keys[send]], UseItem(shared.number, Wait(), False, ""))
        self.assertEqual(mapping.results[keys[read]], QUEUED)

    def test_read_keeps_reviews(self) -> None:
        root, keeper, unit = self.owner_files()
        work = the_list.add(keeper, "Check the inbox", owner=unit.id, source="nate", changes={})
        queue = unit_queue.state_path(unit.id)
        original = {"text": "Read mail", "after": work.id}
        _ = queue.write_text(json.dumps(["Send mail", "Send mail", original, "Old work", "Remove me"]))
        first = owner_mapping.make(unit)
        self.assertEqual(owner_mapping.mapping_path(unit.id), root / "maps" / f"{unit.id}.json")
        entries = [row.entry for row in first.reviewed if row.entry.source == Source.QUEUE]
        self.assertEqual([entry.order for entry in entries], [1, 2, 3, 4, 5])
        self.assertNotEqual(entries[0].key, entries[1].key)
        reviews = (Keep(item=work.number, proof=True), Drop("Duplicate."), Keep(), Keep(), Drop("Retired."))
        for entry, review in zip(entries, reviews, strict=True):
            _ = owner_mapping.mark(unit.id, entry.key, review)
        _ = queue.write_text(json.dumps(["New work", "Send mail", "Send mail", {**original, "after": "release"}, "New title"]))
        second = owner_mapping.make(unit)
        rows = [row for row in second.reviewed if row.entry.source == Source.QUEUE]
        self.assertEqual([row.review for row in rows], [UNREVIEWED, reviews[0], reviews[1], UNREVIEWED, UNREVIEWED])
        self.assertEqual([row.entry.key for row in rows[1:3]], [entry.key for entry in entries[:2]])
        self.assertTrue({entry.key for entry in entries[2:]}.isdisjoint(second.results))
        self.assertEqual(second.results[entries[0].key], UseItem(work.number, Wait(), True, ""))
        self.assertEqual(owner_mapping.load(unit.id), second)

        with file_lock.exclusive(owner_mapping.mapping_path(unit.id).with_suffix(".lock")), file_lock.wait_limit(0):
            with self.assertRaises(file_lock.LockWaitExpired):
                _ = owner_mapping.mark(unit.id, entries[0].key, Drop("Concurrent write."))
            with self.assertRaises(file_lock.LockWaitExpired):
                _ = owner_mapping.make(unit)
        self.assertEqual(owner_mapping.load(unit.id), second)
        errors = io.StringIO()
        with redirect_stderr(errors), redirect_stdout(io.StringIO()):
            self.assertEqual(owner_mapping.main(["mark", unit.id, entries[0].key, "missing", "keep"]), 1)
            self.assertIn("missing", errors.getvalue())
            self.assertEqual(owner_mapping.load(unit.id), second)
            keys = [rows[0].entry.key, rows[3].entry.key]
            self.assertEqual(owner_mapping.main(["mark", unit.id, *keys, "keep"]), 0)
        saved = owner_mapping.load(unit.id)
        self.assertEqual([row.review for row in saved.reviewed if row.entry.key in keys], [Keep(), Keep()])
        self.assertEqual(saved.results[entries[0].key], second.results[entries[0].key])

    def test_only_a_plan_keeps_the_words_of_nate(self) -> None:
        root, _, unit = self.owner_files()
        plan = root / "mail.md"
        _ = plan.write_text("# Mail\n\n### Phase 1 — Send mail  · status: todo\n")
        keys = {row.entry.source: row.entry.key for row in owner_mapping.make(unit, plans=(plan,)).reviewed}
        words, time = 'Yes, "go".\nBoth plans.', "2026-12-25T10:12:00+07:00"

        def mark(key: str, *options: str) -> int:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                return owner_mapping.main(["mark", unit.id, key, "keep", *options])

        said = ("--approved", words, "--approved-at", time)
        self.assertEqual(mark(keys[Source.PLAN], "--item", "9", *said), 0)
        saved = owner_mapping.load(unit.id)
        approved = NateApproval(words, datetime.fromisoformat(time))
        self.assertEqual(saved.results[keys[Source.PLAN]], MakePlan(9, (keys[Source.PHASE],), approved))
        for key, options in ((keys[Source.PHASE], said), (keys[Source.PLAN], said[:2]), (keys[Source.PLAN], said[2:]),
                             (keys[Source.PLAN], (*said[:3], "2026-12-25T10:12:00"))):
            with self.subTest(key=key, options=options):
                self.assertEqual(mark(key, *options), 1)
                self.assertEqual(owner_mapping.load(unit.id), saved)
        approval = "May we send mail?"
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(owner_mapping.main(["mark", unit.id, keys[Source.PLAN], "keep", "--approval", approval]), 1)
        self.assertIn("--approved", errors.getvalue())
        self.assertEqual(owner_mapping.load(unit.id), saved)
        self.assertEqual(mark(keys[Source.PHASE], "--approval", approval), 0)
        phase = owner_mapping.load(unit.id).results[keys[Source.PHASE]]
        assert isinstance(phase, NewItem)
        self.assertEqual(phase.approval, approval)

    def test_read_changes_no_source(self) -> None:
        root, keeper, unit = self.owner_files()
        work = the_list.add(keeper, "Check the address", owner=keeper, source="nate", changes={"unit": unit.name})
        queue = unit_queue.state_path(unit.id)
        _ = queue.write_text(json.dumps([{"text": f"{work.id} Address", "after": f"{unit.name}/2"},
                                         {"text": "Send a copy", "after": work.id}]))
        plans = root / "plans"
        plans.mkdir()
        plan = plans / "mail.md"
        _ = plan.write_text("# Mail\n\n### Phase 1 — Prepare  · status: done\n\n"
                            + "### Phase 2 — Send mail\n\n"
                            + "### Phase 3 — Read mail  · status: todo\n**Depends on:** 1, 2\n")
        later = plans / "mail-next.md"
        _ = later.write_text("- [ ] **Receipts**\n  Show the date.\n- [x] **Labels**\n")
        extra = plans / "archive.md"
        _ = extra.write_text("# Archive\n\n### Phase 4 — Save mail\n")
        finished = plans / "past.md"
        _ = finished.write_text("# Past\n\n### Phase 5 — Finish  · status: done\n")
        history = unit_runs.history_root() / "runs"
        history.mkdir(parents=True)
        missing = plans / "missing.md"
        for doc in (plan, finished, missing):
            start = {"event_type": "run_started", unit_runs.OWNER_FIELD: unit.id,
                     "working_dir": str(root), "plan_doc": str(doc.relative_to(root))}
            _ = (history / f"{doc.stem}.jsonl").write_text(json.dumps(start) + "\n")
        os.environ["SESSION_TEMP_ROOT"] = str(root)
        run = root / unit.name / "unit"
        run.mkdir(parents=True)
        unit = staff.set_run(unit.id, staff.OpenRun(run))
        pending = run / "next_items_pending.md"
        _ = pending.write_text("# Review\n\n## Items to consider\n\nCheck mail.\n\n"
                               + "## Inbox\n- Show names.\n\n  Use both names.\n- Show dates.\n")
        more = plans / "notes.md"
        _ = more.write_text("Save attachments.\n")

        def files() -> dict[Path, bytes]:
            return {path: path.read_bytes() for folder in (list_records.folder(keeper), queue.parent, plans, history, run)
                    for path in folder.rglob("*") if path.is_file()}

        before = files()
        mapping = owner_mapping.make(unit, plans=(extra, extra), add_ons=(more,))
        self.assertEqual(files(), before)
        self.assertIn(missing, mapping.absent)
        self.assertEqual([row.number for row in mapping.unit_rows], [work.number])
        entries = [row.entry for row in mapping.reviewed]
        with redirect_stdout(io.StringIO()) as preview:
            _ = owner_mapping.main(["show", unit.id])
        with self.subTest(review="phases with no status"):
            self.assertIn("Send mail (no status, read as open)", preview.getvalue())
        self.assertCountEqual([(entry.path, entry.source, entry.words) for entry in entries], [
            (queue, Source.QUEUE, f"{work.id} Address"), (queue, Source.QUEUE, "Send a copy"),
            (plan, Source.PLAN, "Mail"), (plan, Source.PHASE, "Send mail"), (plan, Source.PHASE, "Read mail"),
            (later, Source.NEXT, "Receipts Show the date."), (later, Source.NEXT, "Labels"),
            (extra, Source.PLAN, "Archive"), (extra, Source.PHASE, "Save mail"),
            (pending, Source.ADD_ON, "Check mail."), (pending, Source.ADD_ON, "Inbox: Show names. Use both names."),
            (pending, Source.ADD_ON, "Inbox: Show dates."), (more, Source.ADD_ON, "Save attachments."),
        ])
        keys = {entry.words: entry.key for entry in entries}
        for words in ("Mail", f"{work.id} Address", "Send a copy"):
            mapping = owner_mapping.mark(unit.id, keys[words], Keep())
        mapping = owner_mapping.mark(unit.id, keys["Check mail."], AddOnKeep(answer=Answer.NEXT))
        mapping = owner_mapping.mark(unit.id, keys["Save attachments."], Drop("Already available."))
        self.assertEqual(files(), before)
        phase_wait = Wait(entries=(keys["Send mail"],))
        self.assertEqual(mapping.results[keys["Read mail"]], NewItem(ItemState.QUEUED, phase_wait, ""))
        self.assertEqual(mapping.results[keys[f"{work.id} Address"]], UseItem(work.number, phase_wait, False, ""))
        self.assertEqual(mapping.results[keys["Send a copy"]], NewItem(ItemState.QUEUED, Wait(items=(work.number,)), ""))
        self.assertEqual(mapping.results[keys["Labels"]], NotMoved("Done in the old file."))
        self.assertEqual(owner_mapping.load(unit.id), mapping)
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(owner_mapping.main(["show", unit.id]), 0, errors.getvalue())
        self.assertEqual(files(), before)
        lines = output.getvalue().splitlines()
        self.assertIn("13 entries, 8 not reviewed, 4 keep, 1 drop", lines[0])
        self.assertIn(f"not found | {missing}", lines)
        self.assertIn(f'{keys["Check mail."]} | keep | NewProposal() | Check mail.', lines)
        for entry in entries:
            with self.subTest(entry=entry.key):
                self.assertEqual(sum(entry.key in line and entry.words in line for line in lines), 1)

        _ = history.rename(root / "old-runs")
        unit = replace(unit, doc=staff.LiveDoc(remote.local_machine(), plans))
        again = owner_mapping.make(unit)
        self.assertEqual(again, mapping)
        _ = more.write_text("Save another attachment.\n")
        self.assertNotIn(keys["Save attachments."], owner_mapping.current(unit).results)
        self.assertEqual(owner_mapping.load(unit.id), again)

        other = plans / "a_b.md"
        alias = plans / "a-b.md"
        for path in (other, alias):
            _ = path.write_text("# Other\n### Phase 7 — Post  · status: todo\n")
        _ = (plans / "a-b-next.md").write_text(
            "# Next\nSome text\n- **Send** a copy\n\n  with dates.\n- Save it.\n- [x] Done\n"
            + "```\n- Ignore\n```\n## Labels\n- **Need:** names\n- **Target:** page\n")
        sources = owner_mapping.read_sources(unit, plans=(other, alias))
        self.assertEqual([(entry.words, entry.done) for entry in sources.entries if entry.source is Source.NEXT],
                         [("Send a copy with dates.", False), ("Save it.", False), ("Done", True),
                          ("Labels: - **Need:** names - **Target:** page", False)])

    def test_queue_writers_follow_the_work_source(self) -> None:
        _, keeper, unit = self.owner_files()
        path = unit_queue.state_path(unit.id)
        original = b'["Old work", "Keep this entry"]\n'
        _ = path.write_bytes(original)
        unit_queue_map.save(unit.id, ())
        with redirect_stdout(io.StringIO()):
            for words in ("Start this work", "Cancel this work"):
                self.assertEqual(unit_queue.main(["add", "--text", words]), 0)
            for number, command, state in ((1, "done", ItemState.WORKING), (2, "clear", ItemState.CLOSED)):
                with self.subTest(command=command):
                    self.assertEqual(unit_queue.main([command]), 0)
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(list_records.load(keeper, f"L{number}").state, state)


if __name__ == "__main__":
    _ = unittest.main()

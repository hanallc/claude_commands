"""Unit tools use the recorded event ID and time after a restart."""

import io
import json
import os
import shlex
import subprocess
import unittest
from contextlib import redirect_stderr
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import override
from unittest.mock import patch

from scripts.direct import item_steps, pass_record, phase_paths, phase_reservation, recorder_state, work_record
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lib.user_zone import user_zone
from scripts.list_stop import admission
from scripts.production.staff_rows_test_support import RUNNER
from scripts.production import change_review, test_change_review
from scripts.production import list_records, list_settings, staff, test_the_list, the_list
from scripts.production.list_records import ItemState, ItemType, StepStarted, WorkStep, shown_step

KEEPER = test_the_list.MORTY.id
GATE = ("copies.py", "run", "--repo", ".", "--commit", "HEAD", "--", "scripts/lib/py", "gate.py", "--affected")


class ItemStepTests(unittest.TestCase):
    session: Path = Path()

    @override
    def setUp(self) -> None:
        fixture = test_the_list.TheListTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.session = fixture.root / "run"
        self.session.mkdir()
        list_settings.write_model(list_records.folder(KEEPER), list_settings.Model.NEW)

    def working_item(self) -> list_records.ListItem:
        return the_list.add(KEEPER, "Fix the page", owner=RUNNER.id, source="nate",
                            changes={"item_type": ItemType.BUG, "state": ItemState.WORKING})

    def save_run(self, *items: str, role: str = "review", started: float = 0) -> None:
        phases = [{"id": str(index), "instance_id": f"phase-{index}"} for index in range(1, len(items) + 1)]
        for phase, identity in zip(phases, items, strict=True):
            folder = phase_paths.phase_directory(self.session, phase["id"])
            folder.mkdir(parents=True, exist_ok=True)
            work_record.write(folder, work_record.WorkRecord(work_record.WorkKind.ITEM, phase["id"], identity, "start"))
        passed = {"phase": phases[0], "instance_id": role, "kind": role, "started_at": started, "worker_name": "worker"}
        state = {"open_phases": phases, "pass": {"worker": passed}}
        _ = (self.session / recorder_state.STATE_FILENAME).write_text(json.dumps(state))

    def test_tools_keep_one_event_after_restart(self) -> None:
        item = self.working_item()
        store = list_records.item_store(KEEPER)
        for offset, (tool, step) in enumerate((
                ("impl", WorkStep.WRITING), ("test", WorkStep.WRITING), ("review", WorkStep.REVIEWING),
                ("fix", WorkStep.WRITING), ("gate", WorkStep.TESTING), ("checkpoint", WorkStep.MERGING)), 1):
            with self.subTest(tool=tool):
                started = test_the_list.START.timestamp() + offset
                self.save_run(item.id, role=tool, started=started)
                for attempt in range(3):
                    if attempt == 2:
                        # Resume from the saved files in a new session folder.
                        self.session = self.session.rename(self.session.with_name(f"restart-{tool}"))
                    if tool == "gate":
                        item_steps.gate_started(self.session, GATE, "", tool, started, "director", item="")
                    elif tool == "checkpoint":
                        item_steps.checkpoint(self.session, {"phase_instance_id": "phase-1", "timestamp_epoch": started,
                                                             "event_id": tool})
                    else:
                        pass_record.record_pass_step(self.session, tool)
                    saved = list_records.read_item(store, item.id, *store.read(item.id))
                    self.assertIs(shown_step(saved), step)
                    events = [entry.what for entry in saved.log if isinstance(entry.what, StepStarted)
                              and entry.what.event_id == tool]
                    self.assertEqual([(e.step, e.working_count, e.started) for e in events],
                                     [(step, item.working_count, datetime.fromtimestamp(started, UTC))])

    def test_publication_steps_follow_the_workflow_and_current_step(self) -> None:
        code = self.working_item()
        study = the_list.add(KEEPER, "Study the page", owner=RUNNER.id, source="nate",
                             changes={"item_type": ItemType.PROPOSAL, "state": ItemState.WORKING})
        for offset, (item, step, event, expected) in enumerate((
                (code, WorkStep.REPORTING, "draft", WorkStep.WRITING),
                (code, WorkStep.DESIGN, "picture", WorkStep.DESIGN),
                (code, WorkStep.WRITING, "pass", WorkStep.WRITING),
                (code, WorkStep.DESIGN, "picture", WorkStep.WRITING),
                (code, WorkStep.TESTING, "gate", WorkStep.TESTING),
                (code, WorkStep.DESIGN, "later", WorkStep.TESTING),
                (study, WorkStep.DESIGN, "study", WorkStep.INVESTIGATING),
                (study, WorkStep.REPORTING, "report", WorkStep.REPORTING),
                (study, WorkStep.REPORTING, "refresh", WorkStep.REPORTING)), 1):
            with self.subTest(event=event):
                started = test_the_list.START + timedelta(seconds=offset)
                self.assertEqual(item_steps.main([item.id, step.value, event, started.isoformat(), "tool", "runner"]), 0)
                self.assertIs(shown_step(list_records.load(KEEPER, item.id)), expected)
        for item, step, expected_id in ((code, WorkStep.DESIGN, "picture"), (study, WorkStep.REPORTING, "report")):
            self.assertEqual([row.what.event_id for row in list_records.load(KEEPER, item.id).log
                              if isinstance(row.what, StepStarted) and row.what.step is step], [expected_id])

    def test_mac_step_goes_to_natedev(self) -> None:
        item = self.working_item()
        store = list_records.item_store(KEEPER)
        before = store.path(item.id).read_bytes()
        started = test_the_list.START.timestamp() + 0.25
        self.save_run(item.id, started=started)
        calls, fake = self.session / "calls", self.session / "ssh"
        _ = fake.write_text("""#!/bin/sh
if [ "$OFFLINE" = yes ]; then echo "natedev unavailable" >&2; exit 255; fi
for word; do :; done
printf '%s\\n' "$word" >> "$CALLS"
""")
        fake.chmod(0o700)
        with patch.object(staff, "is_owner", return_value=False), patch.dict(os.environ, {
                "ZONE_SSH": str(fake), "CALLS": str(calls), "OFFLINE": "yes"}):
            with redirect_stderr(io.StringIO()) as errors:
                pass_record.record_pass_step(self.session, "review")
            self.assertEqual(errors.getvalue(), "item_steps: natedev: natedev unavailable. The result is not known. " +
                                                "Read the record before you repeat the command.\n")
            os.environ["OFFLINE"] = "no"
            with redirect_stderr(io.StringIO()) as errors:
                pass_record.record_pass_step(self.session, "review")
                self.assertEqual(item_steps.proving({self.session: {"1"}}, lambda _: [
                    {"#": "1", "Item": item.id, "Merged": "today · abc", "Producer": "change maker"}]), set())
            self.assertEqual(errors.getvalue(), "")
        self.assertEqual(store.path(item.id).read_bytes(), before)

        sent = [shlex.split(line) for line in calls.read_text().splitlines()]
        when = datetime.fromtimestamp(started, UTC)
        self.assertEqual([line[line.index("$HOME/.claude/scripts/direct/item_steps.py") + 1:] for line in sent],
                         [[item.id, "reviewing", "review", when.isoformat(), "pass_record", "worker"],
                          [item.id, "proving", "change:abc:1", sent[1][-3], "change_review", "change maker"]])
        # natedev gets the same step again after a lost reply.
        for _ in range(2):
            self.assertEqual(item_steps.main(sent[0][-6:]), 0)
        saved = list_records.read_item(store, item.id, *store.read(item.id))
        self.assertEqual([entry.what for entry in saved.log if isinstance(entry.what, StepStarted)
                          and entry.what.event_id == "review"],
                         [StepStarted("review", item.working_count, "pass_record", "worker", WorkStep.REVIEWING, when)])

    def test_gate_uses_the_named_phase_then_a_unique_matching_head(self) -> None:
        first, second = self.working_item(), self.working_item()
        self.save_run(first.id, second.id)
        environment = fixture_git_environment(self.session)
        for phase in ("1", "2"):
            tree = self.session / phase
            _ = subprocess.run(["git", "init", "-q", str(tree)], check=True, env=environment)
            _ = commit_repository(tree, phase, allow_empty=True, env=environment)
            folder = phase_paths.phase_directory(self.session, phase)
            _ = (folder / phase_reservation.WORKTREE_FILE).write_text(str(tree))
        command = (*GATE[:3], str(self.session / "2"), *GATE[4:])

        def gate(event: str, phase_id: str, item: str, expected: list[str]) -> None:
            item_steps.gate_started(self.session, command, phase_id, event, test_the_list.START.timestamp() + 1,
                                    "unit", item=item)
            self.assertEqual([item.id for item in the_list.records(KEEPER)
                              if any(isinstance(row.what, StepStarted) and row.what.event_id == event for row in item.log)],
                             expected)

        gate("named", "1", "", [first.id])
        gate("head", "", "", [second.id])
        gate("other-item", "1", "L99", [])
        shared = self.session / "shared"
        _ = subprocess.run(["git", "-C", str(self.session / "2"), "worktree", "add", "-q", "--detach", str(shared)],
                           check=True, env=environment)
        folder = phase_paths.phase_directory(self.session, "1")
        _ = (folder / phase_reservation.WORKTREE_FILE).write_text(str(shared))
        gate("ambiguous", "", "", [])
        gate("run-item", "", first.id, [first.id])

    def test_only_a_unique_working_item_on_the_new_model_gets_a_step(self) -> None:
        item = self.working_item()
        path = list_records.item_store(KEEPER).path(item.id)
        facts = the_list.DeliveryFacts("Open the page", "Studio", "I opened the page.")
        for case in ("shared", "no item", "old", "delivered", "closed"):
            with self.subTest(case=case):
                model = list_settings.Model.OLD if case == "old" else list_settings.Model.NEW
                list_settings.write_model(path.parent, model)
                if case == "delivered":
                    _ = the_list.deliver(KEEPER, item.id, facts, source="morty")
                if case == "closed":
                    _ = the_list.close(KEEPER, item.id, "The page works.", source="nate")
                items = (item.id, item.id) if case == "shared" else ("" if case == "no item" else item.id,)
                self.save_run(*items)
                before = path.read_bytes()
                if case == "old":
                    with admission.drained(1):
                        admission.write(admission.StopRecord("test", admission.StopState.STOPPED, self.session))
                    with redirect_stderr(io.StringIO()) as errors:
                        pass_record.record_pass_step(self.session, "review")
                    with admission.drained(1):
                        admission.write(admission.StopRecord("test", admission.StopState.RELEASED, self.session))
                    self.assertEqual(errors.getvalue(), "")
                else:
                    pass_record.record_pass_step(self.session, "review")
                self.assertEqual(path.read_bytes(), before)
        stale = StepStarted("late", item.working_count, "checkpoint", "director", WorkStep.MERGING, test_the_list.START)
        closed = list_records.load(KEEPER, item.id)
        self.assertEqual(the_list.record_step(KEEPER, item.id, stale, source="checkpoint"), closed)
        changed = self.working_item()
        _ = the_list.update(KEEPER, changed.id, {"item_type": ItemType.INVESTIGATION}, source="runner")
        current = list_records.load(KEEPER, changed.id)
        self.assertEqual(the_list.record_step(KEEPER, changed.id, stale, source="checkpoint"), current)

    def test_proving_starts_when_the_change_is_live(self) -> None:
        fixture = test_change_review.ReadyListTests()
        self.addCleanup(fixture.doCleanups)
        self.enterContext(patch.dict(os.environ, fixture_git_environment(self.session), clear=True))
        with patch.object(test_change_review.ReadyListTests, "copies_fixture", False):
            fixture.setUp()
        keeper = test_change_review.KEEPER_ID
        _ = (self.session.parent / ".claude/config/console.conf").write_text(f"page.list.owner={keeper}\n")
        folder = list_records.folder(keeper)
        list_settings.write_model(folder, list_settings.Model.NEW)
        repo, doc = fixture.repo, fixture.doc
        early, merge = fixture.recorded_merge("Check the page")
        _ = the_list.update(keeper, early, {"state": ItemState.WORKING}, source="test")
        merged = test_the_list.START.astimezone(user_zone())
        with patch.object(change_review, "now", return_value=merged):
            _ = change_review.add_changes(repo, doc, "integration", merge)
        checkpoint = StepStarted("checkpoint", list_records.load(keeper, early).working_count, "checkpoint", "director",
                                 WorkStep.MERGING, merged + timedelta(seconds=25))
        _ = the_list.record_step(keeper, early, checkpoint, source="checkpoint")

        def proofs(identity: str) -> list[StepStarted]:
            return [entry.what for entry in list_records.load(keeper, identity).log
                    if isinstance(entry.what, StepStarted) and entry.what.step is WorkStep.PROVING]

        self.assertEqual(proofs(early), [])
        args = (repo, doc, "integration")
        fixture.promote()
        list_settings.write_model(folder, list_settings.Model.OLD)
        _ = change_review.list_ready(*args, review_list=fixture.listing)
        self.assertEqual(proofs(early), [])
        list_settings.write_model(folder, list_settings.Model.NEW)

        # The row already has its item. Only the step needs the List lock.
        lock = list_records.item_store(keeper).lock_path()
        lock.unlink()
        lock.mkdir()
        try:
            with redirect_stderr(io.StringIO()) as errors:
                _ = change_review.list_ready(*args)
            self.assertIn(f"change_review: {early}:", errors.getvalue())
            self.assertEqual(proofs(early), [])
        finally:
            lock.rmdir()

        def add(title: str, state: ItemState) -> str:
            return the_list.add(keeper, title, owner=fixture.unit.id, source="test",
                                changes={"item_type": ItemType.BUG, "state": state}).id

        ready = add("Check the chart", ItemState.WORKING)
        held = add("Restart the service", ItemState.WORKING)
        trailer = add("Restart the server", ItemState.WORKING)
        idle = add("Read the page", ItemState.NEW)
        deployed = fixture.merge_change(
            f"Change-Review: Chart | Read | Chart opens | item {ready}\n"
            + f"Change-Review: Service | Open | Service runs | after restart | item {held}\n"
            + "Change-Review: Server | Open | Server runs | after restart\n"
            + f"Change-Review: Page | Open | Page opens | item {idle}\n"
            + f"Change-Review-Item: {trailer}", branch="another")
        fixture.promote()
        rehearsal = change_review.ListRehearsal.of(self.session)
        _ = change_review.list_ready_rows(*args, rehearsal=rehearsal)
        self.assertEqual([proofs(early), proofs(ready)], [[], []])
        _ = change_review.list_ready(*args)
        self.assertEqual([len(proofs(key)) for key in (early, ready, held, idle)], [1, 1, 0, 0])
        self.assertEqual(proofs(trailer), [])
        first = proofs(early)[0].started
        self.assertGreaterEqual(first, checkpoint.started)
        _ = change_review.list_ready(*args, review_list=fixture.listing)
        self.assertEqual(proofs(early)[0].started, first)
        for _ in range(2):
            _ = change_review.list_ready(*args, selection=change_review.CompletedStep(deployed, "restart"))
            _ = change_review.list_ready(*args)
        self.assertEqual([len(proofs(key)) for key in (early, ready, held, idle)], [1, 1, 1, 0])
        self.assertEqual(len(proofs(trailer)), 1)
        for key in (early, ready, held, trailer):
            self.assertIs(shown_step(list_records.load(keeper, key)), WorkStep.PROVING)

    def test_proving_starts_when_a_moved_change_is_live(self) -> None:
        fixture = test_change_review.ReadyListTests()
        self.addCleanup(fixture.doCleanups)
        self.enterContext(patch.dict(os.environ, fixture_git_environment(self.session), clear=True))
        with patch.object(test_change_review.ReadyListTests, "copies_fixture", False):
            fixture.setUp()
        keeper = test_change_review.KEEPER_ID
        _ = (self.session.parent / ".claude/config/console.conf").write_text(f"page.list.owner={keeper}\n")
        folder = list_records.folder(keeper)
        list_settings.write_model(folder, list_settings.Model.NEW)
        list_settings.write_routes(folder, {list_settings.Family.CHANGES: list_settings.Route.MOVED})
        args = (fixture.repo, fixture.doc, "integration")

        def proofs(identity: str) -> list[StepStarted]:
            return [entry.what for entry in list_records.load(keeper, identity).log
                    if isinstance(entry.what, StepStarted) and entry.what.step is WorkStep.PROVING]

        early, merge = fixture.recorded_merge("Check the page")
        added = the_list.add(keeper, "Check the chart", owner=fixture.unit.id, source="test",
                             changes={"item_type": ItemType.BUG}).id
        for key in (early, added):
            _ = the_list.update(keeper, key, {"state": ItemState.WORKING}, source="test")
        _ = change_review.add_changes(*args, merge)
        self.assertEqual(proofs(early), [])
        later = fixture.merge_change(f"Change-Review: Chart | Read | Chart opens | item {added}", branch="another")
        fixture.promote()
        for _ in range(2):
            _ = change_review.list_ready(*args)
            # The first change has its entry from before the push. The scan makes the entry of the second change.
            for key, commit in ((early, merge), (added, later)):
                item = list_records.load(keeper, key)
                report, = [row.evidence_key for row in list_records.item_reports(item)]
                self.assertEqual([step.event_id for step in proofs(key)], [f"change:{commit[:8]}:{report}"])
                self.assertIs(shown_step(item), WorkStep.PROVING)

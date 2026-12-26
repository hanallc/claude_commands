"""Permission is read-only; backend identities are published before work is sent."""
from __future__ import annotations

import os
import json
import fcntl
import io
from hashlib import sha256
import subprocess
import sys
import warnings
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Literal, cast
from unittest import mock
from uuid import uuid4

from scripts.agents import worker_lifecycle
from scripts.herdr import pane_launch
from scripts.lib import unit_runs
from scripts.lib.unit_runs_test_support import start_new_command
from scripts.lib.transcript_test_support import compressed_copy
from scripts.lib.atomic_file import write_text_atomic
from scripts.direct import claude_worker, pass_record
from scripts.message import sessions
from scripts.production import fake_unit_host, session_staff, staff, worker_admission, showrunners
from scripts.production.staff_test_support import (
    CHECKOUT, StaffTestCase, fixture_member, fixture_runtime_id, fixture_session, fixture_worker,
    production_membership, unit_membership, recorded_showrunner, transcript_fixture,
)
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.agents import remote, stop_resume
from scripts.agents.stop_results import SourceReleased


def record_destination_stop(identities: list[str], identity: str) -> worker_admission.DestinationStopped:
    identities.append(identity)
    return worker_admission.DestinationStopped()


class RecordedDirectorAdmissionTests(StaffTestCase):
    def test_missing_run_owner_and_caller_report_what_is_missing(self) -> None:
        _ = self.tree()
        run = self.root / "ownerless-run"
        run.mkdir()
        record = staff.snapshot()
        with self.assertRaises(ValueError) as missing_run:
            _ = worker_admission.parent(record, run=run)
        self.assertEqual(str(missing_run.exception),
                         f"this run has no owner because {unit_runs.STATE_FILE} names no staff row")
        with self.assertRaises(ValueError) as missing_caller:
            _ = worker_admission.parent(record)
        self.assertEqual(str(missing_caller.exception), "the caller has no staff row and names no unit or production")

    def test_parent_prints_a_state_read_anomaly_once(self) -> None:
        start_new_command(self)
        _, unit, _ = self.tree()
        run = self.root / "bad-state"
        run.mkdir()
        _ = (run / unit_runs.STATE_FILE).write_text("[]")
        record = staff.snapshot()
        with redirect_stderr(io.StringIO()) as errors:
            for _ in range(2):
                self.assertEqual(worker_admission.parent(record, staff_id=unit.current_session, run=run), unit)
        self.assertEqual(errors.getvalue().splitlines(),
                         [f"anomaly: {run / unit_runs.STATE_FILE}: worker state unreadable: expected a JSON object"])

    def test_run_with_owner_staff_id_resolves_its_known_unit(self) -> None:
        production, unit, _ = self.tree()
        run = self.root / "run-with-owner"
        run.mkdir()
        _ = (run / unit_runs.STATE_FILE).write_text(json.dumps({
            "production": production.name, "unit": unit.name,
            "owner_staff_id": unit.id,
        }))
        self.assertEqual(worker_admission.parent(staff.snapshot(), run=run), unit)

    def test_run_owner_resolves_the_renamed_unit_despite_old_state_names(self) -> None:
        production, unit, _ = self.tree()
        run = self.root / "renamed-owner"
        run.mkdir()
        _ = (run / unit_runs.STATE_FILE).write_text(json.dumps({
            "production": production.name, "unit": unit.name, "owner_staff_id": unit.id,
        }))
        renamed = staff.rename(unit.id, "renamed")
        self.assertEqual(worker_admission.parent(staff.snapshot(), run=run), renamed)

    def test_worker_caller_resolves_its_fixed_parent_after_session_replacement(self) -> None:
        _, unit, worker = self.tree()
        current = staff.native_id(fixture_runtime_id("dispatching-worker-current-session"))
        _ = staff.update_current_session(worker.current_session, current)
        before = self.staff_file.read_bytes()
        found = worker_admission.parent(staff.snapshot(), staff_id=current)
        self.assertEqual(found, unit)
        self.assertEqual(self.staff_file.read_bytes(), before)


class WorkerAdmissionTests(StaffTestCase):
    def test_switch_admission_and_publication_keep_the_worker_slot_in_both_directions(self) -> None:
        parent = fixture_member("test_showrunner", name="i1716-gomez-2-worker-parent")
        run = self.root / "switch-run"
        write_text_atomic(run / unit_runs.STATE_FILE, json.dumps({unit_runs.OWNER_FIELD: parent.id}))
        families: tuple[tuple[staff.NativeFamily, staff.NativeFamily], ...] = (("claude", "codex"), ("codex", "claude"))
        for source_family, destination_family in families:
            with self.subTest(source=source_family):
                row = fixture_worker(f"i1716-gomez-2-{source_family}-worker", parent.id)
                row = staff.set_worker_role(row.id, staff.KnownWorkerRole("test"))
                at = datetime.now(timezone.utc)
                row = staff.publish_owner(row, row.current_session, source_family, "natedev", started_at=at)
                before = self.staff_state()
                admitted = worker_admission.admit_switch_worker(row, run)
                self.assertEqual(self.staff_state(), before)
                self.assertEqual((admitted.parent, admitted.slot), (parent.id, worker_admission.ExistingWorkerSlot(row)))

                fenced = staff.fence_switch_owner(row)
                native = fixture_runtime_id(f"i1716-gomez-2-{destination_family}-destination")
                proof = staff.NativeOwnerStart(destination_family, "natedev", datetime.now(timezone.utc))
                home = staff.SessionHome(self.root / (".codex2" if destination_family == "codex" else ".claude3"))
                published = worker_admission.publish_switch_worker(admitted, fenced, native, proof, launch_home=home)
                self.assertEqual((published.row.id, published.row.parent, published.row.home), (row.id, row.parent, home))
                self.assertEqual(published.row.ownership, staff.RecordedOwnership(2, destination_family, "natedev"))
                self.assertEqual(staff.by_current_session(native), published.row)
                self.assertIsNone(staff.by_current_session(row.current_session))

    def test_switch_admission_refuses_stale_owners_and_document_jobs_without_a_write(self) -> None:
        parent = fixture_member("test_showrunner", name="i1716-gomez-2-document-parent")
        worker = fixture_worker("i1716-gomez-2-worker-stale", parent.id)
        worker = staff.set_worker_role(worker.id, staff.KnownWorkerRole("test"))
        stale = worker
        _ = staff.update_current_session(worker.current_session, staff.native_id(
            fixture_runtime_id("i1716-gomez-2-worker-replacement")))
        roles: tuple[staff.WorkerRole, ...] = ("astra-designer", "astra-reviewer")
        job_reason = "document jobs keep their family\nThe saved launch and document access rules use that family."
        cases = [(stale, "worker owner changed")]
        for role in roles:
            job = fixture_worker(f"i1716-gomez-2-{role}", parent.id)
            cases.append((staff.set_worker_role(job.id, staff.KnownWorkerRole(role)), job_reason))
        name = f"i1716-{uuid4().hex[:8]}-bound-job"
        native = staff.native_id(fixture_runtime_id(name))
        bound = staff.publish_document_job(parent, native, name, staff.SessionHome(self.root),
            staff.NativeOwnerStart("codex", "natedev", datetime.now(timezone.utc)), "a" * 64, "reviewer")
        cases.append((staff.set_worker_role(bound.id, staff.KnownWorkerRole("test")), job_reason))
        before = self.staff_state()
        for row, reason in cases:
            with self.subTest(name=row.name), self.assertRaisesRegex(worker_admission.AdmissionRefused, reason):
                _ = worker_admission.admit_switch_worker(row, self.root)
        self.assertEqual(self.staff_state(), before)

    def test_rename_journal_cannot_select_a_holder_by_name_alone(self) -> None:
        owner, _, _ = self.tree()
        state = self.root / "showrunner-state"
        journal = state / "new" / "rename.json"
        journal.parent.mkdir(parents=True)
        _ = journal.write_text(json.dumps({"old": "old", "new": owner.name}))
        with mock.patch.object(showrunners, "SHOWRUNNER_STATE_DIR", state):
            found = session_staff.MemberSources(()).member(
                session_staff.ShowrunnerMember("old"), staff.snapshot(),
            )
        self.assertIsInstance(found, session_staff.NoSuchMember)

    def test_valid_worker_roles_are_retained_by_read_only_start_permission(self) -> None:
        _, unit, _ = self.tree()
        before = self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns
        for supplied in staff.WORKER_ROLES:
            with (self.subTest(role=supplied),
                  mock.patch.dict(os.environ, {"UNIT_TEAM_ROLE": supplied}),
                  mock.patch.object(staff, "runtime_id", return_value=unit.current_session)):
                allowed = worker_admission.admit("new-worker", self.root)
                self.assertEqual((allowed.name, allowed.parent, allowed.slot),
                                 ("new-worker", unit.id, worker_admission.NewWorkerSlot()))
                self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), before)

    def test_start_permission_creates_no_row_and_publication_uses_the_returned_thread(self) -> None:
        _, unit, _ = self.tree()
        self.assertEqual(staff.find(kind="worker", parent=unit.id), [self.tree()[2]])
        for retained_home in (False, True):
            with self.subTest(retained_home=retained_home):
                name = "test-home" if retained_home else "test"
                before = self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns
                with mock.patch.object(staff, "runtime_id", return_value=unit.id):
                    allowed = worker_admission.admit(name, self.root)
                self.assertIsInstance(allowed, worker_admission.WorkerStartAllowed)
                self.assertEqual((allowed.name, allowed.parent, allowed.slot),
                                 (name, unit.id, worker_admission.NewWorkerSlot()))
                self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), before)
                thread = fixture_runtime_id("returned-" + name + "-thread")
                home = self.root / "codex"
                if retained_home:
                    fixture_session(thread, staff.CodexBackend(home))
                published = worker_admission.publish(allowed, thread)
                self.assertIsInstance(published, worker_admission.PublishedWorker)
                self.assertEqual((published.row.id, published.row.name, published.row.parent),
                                 (thread, name, staff.ReportsTo(unit.id)))
                self.assertEqual(published.row.home, staff.SessionHome(home) if retained_home else staff.HomeUnknown())
                self.assertEqual(staff.by_id(staff.StaffId(thread)), published.row)
                if retained_home:
                    self.assertEqual(staff.backend(published.row), staff.CodexBackend(home))
                after = self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns
                self.assertEqual(worker_admission.publish(allowed, thread), published)
                self.assertEqual((self.staff_file.read_bytes(), self.staff_file.stat().st_mtime_ns), after)

    def test_codex_unit_admits_under_its_fixed_parent_id_after_thread_replacement(self) -> None:
        _, unit, _ = self.tree()
        current = staff.native_id(fixture_runtime_id("codex-unit-replaced-thread"))
        changed = staff.update_current_session(unit.current_session, current)
        before = self.staff_file.read_bytes()
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": current}):
            allowed = worker_admission.admit("test", self.root)
        self.assertEqual(allowed.parent, unit.id)
        self.assertEqual(staff.by_id(unit.id), changed)
        self.assertEqual(self.staff_file.read_bytes(), before)
        worker = worker_admission.publish(allowed, fixture_runtime_id("worker-of-codex"))
        self.assertEqual(worker.row.parent, staff.ReportsTo(unit.id))
        self.assertEqual(staff.by_current_session(current), changed)
        self.assertIsNone(staff.by_current_session(unit.id))

    def test_permission_is_read_only_and_publication_uses_the_fixed_parent(self) -> None:
        _, unit, existing = self.tree()
        for replaced in (False, True):
            if replaced:
                previous = unit.current_session
                unit = staff.update_current_session(previous, staff.native_id(fixture_runtime_id("replaced-director")))
                self.assertIsNone(staff.by_current_session(previous))
            with self.subTest(replaced=replaced), mock.patch.dict(os.environ, {"CODEX_THREAD_ID": unit.current_session}):
                before = self.staff_state()
                allowed = worker_admission.admit("new-worker", self.root)
                with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                    repeated = worker_admission.admit("new-worker", self.root)
                self.assertEqual(repeated, allowed)
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(errors.getvalue(), "")
                self.assertEqual((allowed.name, allowed.parent, allowed.slot),
                                 ("new-worker", unit.id, worker_admission.NewWorkerSlot()))
                self.assertEqual(self.staff_state(), before)
                self.assertEqual(staff.find(kind="worker", parent=unit.id), [existing])
            thread = fixture_runtime_id(f"returned-{replaced}")
            published = worker_admission.publish(allowed, thread)
            self.assertEqual((published.row.id, published.row.name, published.row.parent),
                             (thread, "new-worker", staff.ReportsTo(unit.id)))
            self.assertEqual(staff.by_id(staff.StaffId(thread)), published.row)
            self.assertEqual(staff.by_id(unit.id), unit)
            self.assertEqual(staff.by_current_session(unit.current_session), unit)
            after = self.staff_state()
            self.assertEqual(worker_admission.publish(allowed, thread), published)
            self.assertEqual(self.staff_state(), after)
            _ = staff.retire(published.row.id)

    def test_replacement_changes_only_current_session_and_leaves_the_fixed_graph_unchanged(self) -> None:
        _, unit, old = self.tree()
        sibling = staff.ensure_worker(staff.native_id(fixture_runtime_id("sibling-thread")), "test", unit.id)
        with mock.patch.object(staff, "runtime_id", return_value=unit.id):
            allowed = worker_admission.admit(old.name, self.root)
        thread = fixture_runtime_id("replacement-thread")
        before = self.staff_file.read_bytes()
        result = worker_admission.publish(allowed, thread)
        self.assertEqual(result.row, replace(old, current_session=staff.StaffId(thread)))
        self.assertEqual(staff.by_id(old.id), result.row)
        self.assert_only_current_session_changed(before, old, thread)
        self.assertIsNone(staff.by_current_session(old.current_session))
        self.assertEqual(staff.by_current_session(thread), result.row)
        self.assertEqual(staff.by_id(sibling.id), sibling)
        self.assertEqual(staff.by_id(unit.id), unit)

        for background_start in (False, True):
            with self.subTest(recorded_owner=True, background_start=background_start):
                prefix = f"i1716-{uuid4().hex[:8]}-1"
                runner = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
                parent = fixture_member("test_unit", name=f"{prefix}-unit-director", parent=runner.id)
                worker = fixture_worker(f"{prefix}-worker", parent.id)
                host = remote.local_machine()
                family = "claude" if background_start else "codex"
                owner = staff.publish_owner(worker, worker.current_session, family, host,
                                            started_at=datetime.now(timezone.utc))
                allowed = worker_admission.admit(worker.name, self.root, reference=worker.id)
                native = staff.native_id(fixture_runtime_id(f"{prefix}-replacement"))
                pid = os.getpid()
                registry = Path(os.environ["NOTIFIER_SESSIONS_DIR"]) / f"{pid}.json"
                write_text_atomic(registry, json.dumps({"pid": pid, "sessionId": native, "name": worker.name,
                    "messagingSocketPath": "", "procStart": sessions.process_start(pid), "updatedAt": 1}))
                if background_start:
                    result = worker_admission.switch_worker(allowed, "claude",
                        start=lambda handoff: staff.runtime_id(pid),
                        dispatch=worker_admission.DispatchOwner.TURN_SUBMISSION,
                        cleanup=lambda session: worker_admission.NoDestinationToStop())
                else:
                    result = worker_admission.publish(allowed, native)
                self.assertEqual(result.row, replace(owner, current_session=native,
                    ownership=staff.RecordedOwnership(2, "claude", host)))
                self.assertEqual(staff.by_id(worker.id), result.row)
                self.assertEqual(staff.by_id(parent.id), parent)


class TurnEndedWithReplyTests(StaffTestCase):
    def transcript(self, *records: dict[str, object]) -> Path:
        path = self.root / f"turn-{uuid4().hex}.jsonl"
        write_text_atomic(path, "".join(json.dumps(record) + "\n" for record in records))
        return path

    def test_a_codex_turn_that_ended_with_a_reply_waits(self) -> None:
        prompt: dict[str, object] = {"type": "event_msg", "payload": {"type": "user_message", "message": "Do the work."}}
        reply: dict[str, object] = {"type": "event_msg", "payload": {"type": "agent_message", "message": "I wait for the run."}}
        ended: dict[str, object] = {"type": "event_msg", "payload": {"type": "task_complete"}}
        aborted: dict[str, object] = {"type": "event_msg", "payload": {"type": "turn_aborted"}}
        self.assertTrue(worker_admission.turn_ended_with_reply(self.transcript(prompt, reply, ended)))
        # A newer input, an aborted turn or a turn with no reply leaves the worker in the middle of its pass.
        self.assertFalse(worker_admission.turn_ended_with_reply(self.transcript(prompt, reply, ended, prompt)))
        self.assertFalse(worker_admission.turn_ended_with_reply(self.transcript(prompt, reply, aborted)))
        self.assertFalse(worker_admission.turn_ended_with_reply(self.transcript(prompt, ended)))

    def test_a_claude_turn_that_ended_with_a_reply_waits(self) -> None:
        prompt: dict[str, object] = {"type": "user", "message": {"role": "user", "content": "Do the work."}}
        reply: dict[str, object] = {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "I wait for the run."}]}}
        ended: dict[str, object] = {"type": "system", "subtype": "turn_duration", "durationMs": 1000}
        self.assertTrue(worker_admission.turn_ended_with_reply(self.transcript(prompt, reply, ended)))
        self.assertFalse(worker_admission.turn_ended_with_reply(self.transcript(prompt, reply)))

    def test_a_torn_transcript_gives_no_proof(self) -> None:
        path = self.root / "torn.jsonl"
        write_text_atomic(path, '{"type": "user"')
        with self.assertRaises(ValueError):
            _ = worker_admission.turn_ended_with_reply(path)


class FamilyHandoffTests(StaffTestCase):
    def test_restored_cross_family_workers_skip_full_transcript_extract(self) -> None:
        families: tuple[staff.NativeFamily, ...] = ("claude", "codex")
        for family in families:
            with self.subTest(family=family):
                name = f"i1716-{uuid4().hex[:8]}-3b-review"
                allowed, _, _ = self.source(family, worker_name=name)
                assert isinstance(allowed.slot, worker_admission.ExistingWorkerSlot)
                row = allowed.slot.row
                completion = str(uuid4())
                context = allowed.run / "catch-up.md"
                content = b"Saved catch-up context.\n"
                _ = context.write_bytes(content)
                recorded: dict[str, object] = {"worker_id": row.id, "status": "active",
                    "assignment_recovery": {"completion_id": completion, "catch_up_file": str(context),
                                            "artifact_hashes": {str(context): sha256(content).hexdigest()}}}
                pass_record.set_assignment_delivery_state(recorded, completion, pass_record.AssignmentDeliveryState.ACCEPTED)
                pass_record.write_state(allowed.run, {"pass": {"review": recorded}})
                destination = "codex" if family == "claude" else "claude"
                identity = fixture_runtime_id(f"{name}-{destination}")
                backend = staff.CodexBackend(self.root / "destination-codex") if destination == "codex" else staff.ClaudeBackend()
                fixture_session(identity, backend)

                def start(handoff: worker_admission.FamilyHandoff) -> str:
                    assert isinstance(handoff, worker_admission.CatchUpHandoff)
                    self.assertEqual(handoff.context, context)
                    self.assertEqual(handoff.opening(), f"Read the catch-up context in {json.dumps(str(context))}.")
                    return identity

                with (mock.patch.object(worker_admission, "extract_transcript",
                                        side_effect=AssertionError("the restored worker read the full transcript")),
                      mock.patch.object(stop_resume, "release_source", return_value=SourceReleased())):
                    published = worker_admission.switch_worker(allowed, destination, start=start,
                        dispatch=worker_admission.DispatchOwner.TURN_SUBMISSION,
                        cleanup=lambda _identity: worker_admission.NoDestinationToStop())
                self.assertEqual(published.row.current_session, identity)

    def test_new_work_starts_an_empty_session_without_an_extract(self) -> None:
        families: tuple[staff.NativeFamily, ...] = ("claude", "codex")
        for family in families:
            with self.subTest(family=family):
                allowed, transcript, _ = self.source(family, worker_name="new-work")
                assert isinstance(allowed.slot, worker_admission.ExistingWorkerSlot)
                row = allowed.slot.row
                worker_admission.record_dispatch(allowed, "earlier-change", worker_admission.SwitchState.CREATION_INTENT_RECORDED)
                identity = fixture_runtime_id(f"new-work-{family}-next")
                fixture_session(identity, staff.ClaudeBackend() if family == "claude" else staff.CodexBackend(self.root / "codex"))

                def start(handoff: worker_admission.FamilyHandoff) -> str:
                    self.assertIsInstance(handoff, worker_admission.NoFamilyHandoff)
                    return identity

                with (mock.patch.object(worker_admission, "extract_transcript",
                                        side_effect=AssertionError("new work read the old conversation")),
                      mock.patch.object(stop_resume, "release_source", return_value=SourceReleased()) as release):
                    published = worker_admission.switch_worker(allowed, family, start=start,
                        dispatch=worker_admission.DispatchOwner.TURN_SUBMISSION,
                        cleanup=lambda _identity: worker_admission.NoDestinationToStop(),
                        conversation=worker_admission.SourceConversation.LEAVE)
                release.assert_called_once()
                self.assertEqual((published.row.id, published.row.current_session), (row.id, identity))
                self.assertIs(worker_admission.dispatch_record(allowed.run, allowed.name).state,
                              worker_admission.SwitchState.NO_RECORD)
                self.assertTrue(transcript.is_file())

    def test_claude_transcript_entries_ignore_api_request_blobs(self) -> None:
        for kind, expected in (("api-request-blob", ""), ("user", "user:\nThe request"),
                               ("assistant", "assistant:\nThe request")):
            with self.subTest(kind=kind):
                self.assertEqual(worker_admission.transcript_entry({
                    "type": kind,
                    "message": {"role": "assistant" if kind == "assistant" else "user",
                                "content": [{"type": "text", "text": "The request"}]},
                }, set()), expected)
        for record_type, message_type, role, expected in (
                ("response_item", "agent_message", "", ""),
                ("event_msg", "agent_message", "", "assistant:\nThe request"),
                ("response_item", "message", "assistant", "assistant:\nThe request")):
            with self.subTest(record_type=record_type, message_type=message_type):
                self.assertEqual(worker_admission.transcript_entry({
                    "type": record_type, "payload": {
                        "type": message_type, "role": role, "content": [{"type": "output_text", "text": "The request"}],
                    },
                }, set()), expected)

    def source(self, family: Literal["claude", "codex"], *, turns: int = 1,
               malformed: bool = False, worker_name: str = "switch") -> tuple[worker_admission.WorkerStartAllowed, Path,
                                                tuple[list[str], list[str], list[str]]]:
        if worker_name.startswith("i1716-"):
            runner = fixture_member("test_showrunner", name="i1716-handoff-runner")
            unit = fixture_member("test_unit", name="i1716-handoff-director", parent=runner.id)
        else:
            _, unit, _ = self.tree()
        tree = self.root / "worktree"
        tree.mkdir(exist_ok=True)
        _ = staff.set_worktree(unit.id, staff.PresentWorktree("natedev", tree), expected=unit.worktree)
        backend = staff.ClaudeBackend() if family == "claude" else staff.CodexBackend(self.root / "codex")
        row = fixture_worker(worker_name + "-" + family, unit.id, backend=backend)
        path, evidence = transcript_fixture(row, backend, turns=turns, malformed=malformed)
        run = self.root / ("run-" + family)
        run.mkdir(exist_ok=True)
        return worker_admission.WorkerStartAllowed(row.name, unit.id, run,
            worker_admission.ExistingWorkerSlot(row)), path, evidence




    def test_family_switch_uses_native_release_without_run_discovery(self) -> None:
        cases: tuple[tuple[Literal["claude", "codex"], bool, bool], ...] = (
            ("claude", False, True), ("claude", True, True),
            ("codex", False, True), ("codex", True, True), ("claude", False, False))
        for family, stopped, retained_launch in cases:
            allowed, _, _ = self.source(family, worker_name=f"native-{stopped}-{retained_launch}")
            assert isinstance(allowed.slot, worker_admission.ExistingWorkerSlot)
            row = allowed.slot.row
            result = stop_resume.Stopped(row.current_session, 123) if stopped else stop_resume.NotRunning(row.current_session)
            identity = fixture_runtime_id(f"native-{family}-{stopped}-{retained_launch}")
            backend = staff.ClaudeBackend() if family == "codex" else staff.CodexBackend(self.root / "destination")
            fixture_session(identity, backend)
            if not retained_launch:
                for path in pane_launch.record_directory().glob("*.json"):
                    path.unlink()

            def dispatch(published: worker_admission.PublishedWorker) -> worker_admission.SwitchState:
                self.assertEqual(staff.backend(published.row), backend)
                self.assertEqual(staff.by_id(published.row.id), published.row)
                return worker_admission.SwitchState.ASSIGNMENT_ACCEPTED

            with (mock.patch.object(stop_resume, "stop", return_value=result),
                  mock.patch.object(session_staff, "worker_run_index", side_effect=AssertionError("unnecessary run discovery"))):
                published = worker_admission.switch_worker(allowed, "claude" if family == "codex" else "codex",
                    start=lambda handoff: identity, dispatch=dispatch, cleanup=lambda identity: worker_admission.NoDestinationToStop(),
                    launch_home=staff.SessionHome(backend.codex_home) if isinstance(backend, staff.CodexBackend) else staff.HomeUnknown())
            self.assertEqual(published.row.id, row.id)
            self.assertEqual(published.row.current_session, identity)

    def test_sibling_slots_can_launch_together_and_equal_slots_refuse_contention(self) -> None:
        _, unit, _ = self.tree()
        for equal in (False, True):
            name = "equal" if equal else "first"
            sibling = name if equal else "second"
            allowed = worker_admission.WorkerStartAllowed(name, unit.id, self.root, worker_admission.NewWorkerSlot())
            identity = fixture_runtime_id("slot-" + name)
            fixture_session(identity, staff.ClaudeBackend())
            program = 'import sys\nfrom pathlib import Path\nfrom scripts.production import staff, worker_admission as admission\nfrom scripts.production.staff_test_support import fixture_session, fixture_runtime_id\nallowed = admission.WorkerStartAllowed(sys.argv[2], staff.StaffId(sys.argv[1]), Path(sys.argv[3]), admission.NewWorkerSlot())\nidentity = fixture_runtime_id("slot-child-" + sys.argv[2])\nfixture_session(identity, staff.ClaudeBackend())\ntry:\n    admission.switch_worker(allowed, "claude", start=lambda handoff: identity, dispatch=admission.DispatchOwner.TURN_SUBMISSION, cleanup=lambda identity: admission.NoDestinationToStop())\nexcept admission.AdmissionRefused:\n    raise SystemExit(2)\n'
            def start(_handoff: worker_admission.FamilyHandoff) -> str:
                child = subprocess.run([sys.executable, "-c", program, unit.id, sibling, str(self.root)],
                    env=staff.child_environment(os.environ), cwd=CHECKOUT, capture_output=True, text=True,
                    timeout=TEST_HANG_GUARD_SECS, check=False)
                self.assertEqual(child.returncode, 2 if equal else 0, child.stdout + child.stderr)
                return identity

            _ = worker_admission.switch_worker(allowed, "claude", start=start, dispatch=worker_admission.DispatchOwner.TURN_SUBMISSION, cleanup=lambda identity: worker_admission.NoDestinationToStop())
            self.assertEqual(len([row for row in staff.local_snapshot().find(kind="worker", parent=unit.id) if row.name == name]), 1)

    def test_both_formats_keep_complete_histories_and_report_malformed_records_once(self) -> None:
        for family in ("claude", "codex"):
            for malformed, compressed in ((False, False), (False, True), (True, False), (True, True)):
                with self.subTest(family=family, malformed=malformed, compressed=compressed):
                    allowed, source, evidence = self.source(family, turns=90 if not malformed else 3,
                                                            malformed=malformed)
                    assert isinstance(allowed.slot, worker_admission.ExistingWorkerSlot)
                    patch = "*** Begin Patch\n*** Update File: old.py\n*** Move to: moved.py\n@@\n-old\n+new\n*** End Patch"
                    calls = ["await tools.apply_patch(" + json.dumps(patch) + ");",
                             "const example = " + json.dumps("tools.apply_patch(" + json.dumps(patch.replace("old.py", "quoted.py")) + ")") + ";"]
                    with source.open("a") as transcript:
                        for call in calls:
                            _ = transcript.write(json.dumps({"type": "response_item", "payload": {
                                "type": "custom_tool_call", "name": "exec", "input": call}}) + "\n")
                    stored = compressed_copy(source) if compressed else source
                    before = stored.read_bytes(), self.staff_file.read_bytes()
                    with redirect_stderr(io.StringIO()) as errors:
                        handoff = worker_admission.extract_transcript(allowed.slot.row, allowed.run,
                            staff.ClaudeBackend() if family == "claude" else staff.CodexBackend(self.root / "codex"))
                    assert isinstance(handoff, worker_admission.TranscriptHandoff)
                    text = handoff.extract.read_text()
                    for expected in (*evidence[0], *evidence[1], *evidence[2]):
                        self.assertIn(expected, text)
                    self.assertIn("old.py", text)
                    self.assertIn("moved.py", text)
                    self.assertNotIn("quoted.py", text)
                    self.assertNotIn("await tools", text)
                    self.assertNotIn("PRIVATE_TOOL_REQUEST", text)
                    self.assertNotIn("PRIVATE_TOOL_OUTPUT", text)
                    self.assertEqual(handoff.source, source)
                    self.assertTrue(handoff.extract.is_relative_to(allowed.run))
                    prompt = handoff.opening()
                    self.assertLess(prompt.index(str(handoff.extract)), prompt.index(str(source)))
                    self.assertIn("only when the extract does not answer", prompt)
                    if compressed:
                        self.assertEqual((stored.read_bytes(), self.staff_file.read_bytes()), before)
                    else:
                        self.assertEqual((source.read_bytes(), self.staff_file.read_bytes()), before)
                    self.assertEqual(len(errors.getvalue().splitlines()), int(malformed), errors.getvalue())
                    if malformed:
                        self.assertIn(allowed.name, errors.getvalue())

    def test_codex_patch_with_escaped_backticks_compiles_without_warnings(self) -> None:
        source = Path(worker_admission.__file__)
        patch = "*** Begin Patch\n*** Update File: part`one.py\n*** End Patch"
        literal = json.dumps(patch).replace("`", r"\`").replace("one", r"\one")
        changed: set[str] = set()
        with warnings.catch_warnings():
            warnings.simplefilter("error", SyntaxWarning)
            _ = compile(source.read_bytes(), str(source), "exec")
            _ = worker_admission.transcript_entry({"type": "response_item", "payload": {
                "type": "custom_tool_call", "name": "exec", "input": f"await tools.apply_patch({literal});"}}, changed)
        self.assertEqual(changed, {"part`one.py"})

    def test_codex_patch_paths_with_surrogates_keep_the_handoff_readable(self) -> None:
        allowed, source, _ = self.source("codex")
        assert isinstance(allowed.slot, worker_admission.ExistingWorkerSlot)
        with source.open("a", encoding="utf-8") as transcript:
            for name in (r"paired\uD83D\uDE00.py", r"lone-high\uD83D.py", r"lone-low\uDE00.py"):
                patch = f"*** Begin Patch\\n*** Update File: {name}\\n*** End Patch"
                _ = transcript.write(json.dumps({"type": "response_item", "payload": {
                    "type": "custom_tool_call", "name": "exec", "input": f"await tools.apply_patch(`{patch}`);"}}) + "\n")
        with warnings.catch_warnings(), redirect_stderr(io.StringIO()) as errors:
            warnings.simplefilter("error", SyntaxWarning)
            handoff = worker_admission.extract_transcript(allowed.slot.row, allowed.run,
                staff.CodexBackend(self.root / "codex"))
        assert isinstance(handoff, worker_admission.TranscriptHandoff)
        text = handoff.extract.read_text(encoding="utf-8")
        self.assertIn("paired😀.py", text)
        self.assertNotIn("lone-", text)
        self.assertEqual(errors.getvalue(), "")

    def test_codex_source_uses_the_newest_saved_transcript_mtime(self) -> None:
        identity = fixture_runtime_id("archived-source")
        for compressed in (False, True):
            with self.subTest(compressed=compressed):
                home = self.root / f"source-{compressed}"
                older = home / "sessions" / f"rollout-{identity}.jsonl"
                newer = home / "archived_sessions" / f"rollout-{identity}.jsonl"
                for path, message, timestamp in ((older, "Old assignment", 1), (newer, "Saved assignment", 2)):
                    write_text_atomic(path, json.dumps({"type": "event_msg", "payload": {
                        "type": "user_message", "message": message}}) + "\n")
                    os.utime(path, (timestamp, timestamp))
                stored = compressed_copy(newer) if compressed else newer
                source = worker_admission.codex_transcript_source(identity, home)
                self.assertEqual(source, stored)
                self.assertEqual(list(worker_admission.transcript_entries(source, set())), ["user:\nSaved assignment"])

    def test_unavailable_transcript_reports_one_anomaly(self) -> None:
        allowed, source, _ = self.source("claude")
        assert isinstance(allowed.slot, worker_admission.ExistingWorkerSlot)
        for unavailable in ("unreadable", "missing"):
            with self.subTest(unavailable=unavailable):
                if unavailable == "unreadable":
                    _ = source.write_bytes(b"\xff")
                else:
                    source.unlink()
                with redirect_stderr(io.StringIO()) as errors:
                    handoff = worker_admission.extract_transcript(allowed.slot.row, allowed.run, staff.ClaudeBackend())
                assert isinstance(handoff, worker_admission.TranscriptUnavailable)
                self.assertTrue(handoff.reason)
                self.assertEqual(len(errors.getvalue().splitlines()), 1, errors.getvalue())

    def test_dispatch_update_preserves_a_request_replaced_before_the_exclusive_lock(self) -> None:
        allowed = self.source("claude")[0]
        worker_admission.record_dispatch(allowed, "old-request", worker_admission.SwitchState.DISPATCH_IN_FLIGHT)
        original = worker_lifecycle.acquire_flock
        saved: list[bytes] = []
        path = worker_admission.switch_record_path(allowed.run, allowed.name)

        def supersede(handle: int | worker_lifecycle.LockFileDescriptor, *, mode: int = fcntl.LOCK_EX,
                      deadline: float = worker_lifecycle.NO_LOCK_DEADLINE) -> None:
            if mode == fcntl.LOCK_EX and not saved:
                with mock.patch.object(worker_lifecycle, "acquire_flock", original):
                    worker_admission.record_dispatch(allowed, "new-request",
                                                     worker_admission.SwitchState.CREATION_INTENT_RECORDED)
                saved.append(path.read_bytes())
            original(handle, mode=mode, deadline=deadline)

        with mock.patch.object(worker_lifecycle, "acquire_flock", side_effect=supersede):
            worker_admission.record_dispatch(allowed, "old-request",
                worker_admission.SwitchState.ASSIGNMENT_ACCEPTED, expected_request="old-request")
        self.assertEqual(path.read_bytes(), saved[0])
        self.assertEqual(worker_admission.dispatch_record(allowed.run, allowed.name), worker_admission.DispatchRecord(
            "new-request", worker_admission.SwitchState.CREATION_INTENT_RECORDED))
        worker_admission.record_dispatch(allowed, "new-request",
            worker_admission.SwitchState.ASSIGNMENT_ACCEPTED, expected_request="new-request")
        self.assertEqual(worker_admission.dispatch_record(allowed.run, allowed.name), worker_admission.DispatchRecord(
            "new-request", worker_admission.SwitchState.ASSIGNMENT_ACCEPTED))

    def test_pending_dispatch_accepts_an_unset_state_and_reports_an_unreadable_record(self) -> None:
        allowed = self.source("claude")[0]
        prompt = allowed.run / "assignment.txt"
        write_text_atomic(prompt, "Complete this assignment.\n")
        worker_admission.record_dispatch(allowed, worker_admission.assignment_id(prompt), worker_admission.SwitchState.NO_RECORD)
        self.assertTrue(worker_admission.dispatch_pending(allowed.run, allowed.name, prompt))
        path = worker_admission.switch_record_path(allowed.run, allowed.name)
        write_text_atomic(path, "{torn")
        with redirect_stderr(io.StringIO()) as errors:
            pending = worker_admission.dispatch_pending(allowed.run, allowed.name, prompt)
        self.assertFalse(pending)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn(f"anomaly: {allowed.name}:", errors.getvalue())
        self.assertIn(str(path), errors.getvalue())

    def test_unknown_dispatch_state_reports_an_anomaly_and_allows_admission(self) -> None:
        allowed = self.source("claude")[0]
        write_text_atomic(worker_admission.switch_record_path(allowed.run, allowed.name), json.dumps({"dispatch_state": "invalid"}))
        before = self.staff_state()
        with redirect_stderr(io.StringIO()) as errors:
            record = worker_admission.dispatch_record(allowed.run, allowed.name)
            repeated = worker_admission.admit(allowed.name, allowed.run, reference=allowed.lock_reference)
        self.assertEqual(errors.getvalue().splitlines(),
                         [f"anomaly: {allowed.name}: unknown dispatch_state 'invalid'; using NO_RECORD"])
        self.assertEqual(record.state, worker_admission.SwitchState.NO_RECORD)
        self.assertEqual(repeated, allowed)
        self.assertEqual(self.staff_state(), before)

    def test_switch_preserves_staff_graph_build_folder_and_held_messages_before_dispatch(self) -> None:
        families: tuple[Literal["claude", "codex"], ...] = ("claude", "codex")
        for family in families:
            interrupted = family == "claude"
            with self.subTest(family=family, interrupted=interrupted):
                allowed, source, evidence = self.source(family)
                assert isinstance(allowed.slot, worker_admission.ExistingWorkerSlot)
                old = allowed.slot.row
                destination = "codex" if family == "claude" else "claude"
                identity = fixture_runtime_id("new-" + destination)
                expected = replace(old, current_session=staff.StaffId(identity),
                    home=staff.SessionHome(self.root / "destination-codex") if destination == "codex" else old.home)
                inbox = session_staff.inbox_path(old.id)
                inbox.parent.mkdir(parents=True, exist_ok=True)
                _ = inbox.write_text(json.dumps({"messages": ["held work"], "accepting_messages": True}))
                previous_run = self.root / (f"previous-director-{family}-{interrupted}")
                previous_run.mkdir()
                parent = staff.by_id(allowed.parent)
                assert parent is not None
                _ = staff.update_current_session(parent.current_session, staff.native_id(
                    fixture_runtime_id(f"next-director-{family}-{interrupted}")))
                tree = session_staff.worker_directory(staff.snapshot(), old.id)
                before = self.staff_state()
                held_messages = inbox.read_bytes()
                events: list[str] = []
                attempts: list[worker_admission.FamilyHandoff] = []

                def locked() -> None:
                    with (self.staff_file.parent / "rows" / f"{old.id}.lock").open("a") as probe:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

                def stop(reference: str, kind: str) -> stop_resume.Stopped:
                    self.assertEqual(reference, old.id)
                    self.assertEqual(kind, family)
                    locked()
                    events.append("stop")
                    return stop_resume.Stopped(old.current_session, 987654)

                def start(handoff: worker_admission.FamilyHandoff) -> str:
                    locked()
                    self.assertTrue(worker_admission.dispatch_record(allowed.run, allowed.name).assignment_id)
                    self.assertEqual(staff.by_id(old.id), old)
                    assert isinstance(handoff, worker_admission.TranscriptHandoff)
                    self.assertEqual(handoff.source, source)
                    self.assertIn(evidence[0][0], handoff.extract.read_text())
                    fixture_session(identity, staff.CodexBackend(self.root / "destination-codex")
                                    if destination == "codex" else staff.ClaudeBackend())
                    events.append("start")
                    return identity

                def dispatch(published: worker_admission.PublishedWorker) -> worker_admission.SwitchState:
                    locked()
                    self.assertEqual(events, ["stop", "start"] if not attempts else ["stop", "start", "dispatch"])
                    self.assertEqual(published.row, expected)
                    self.assertEqual(staff.by_id(old.id), published.row)
                    self.assertIsInstance(published.handoff, worker_admission.TranscriptHandoff)
                    events.append("dispatch")
                    attempts.append(published.handoff)
                    if interrupted and len(attempts) == 1:
                        worker_admission.record_dispatch(allowed, "stable-assignment", worker_admission.SwitchState.DISPATCH_IN_FLIGHT)
                        raise OSError("dispatch interrupted")
                    if interrupted:
                        self.assertEqual(worker_admission.dispatch_record(allowed.run, allowed.name).state, worker_admission.SwitchState.DISPATCH_IN_FLIGHT)
                    return worker_admission.SwitchState.ASSIGNMENT_ACCEPTED

                cleaned: list[str] = []
                with mock.patch.object(stop_resume, "stop", side_effect=stop):
                    if interrupted:
                        with self.assertRaisesRegex(OSError, "dispatch interrupted"):
                            _ = worker_admission.switch_worker(allowed, destination,
                                start=start, dispatch=dispatch, cleanup=partial(record_destination_stop, cleaned), request="stable-assignment")
                    allowed = worker_admission.admit(old.name, allowed.run, reference=old.id)
                    result = worker_admission.switch_worker(allowed, destination,
                        start=start, dispatch=dispatch, cleanup=partial(record_destination_stop, cleaned), request="stable-assignment")
                self.assertEqual(result.row, expected)
                self.assertEqual(events, ["stop", "start", *(["dispatch"] * (2 if interrupted else 1))])
                self.assertEqual(cleaned, [])
                self.assertEqual(len(attempts), 2 if interrupted else 1)
                self.assertEqual(attempts[0], attempts[-1])
                assert isinstance(attempts[-1], worker_admission.TranscriptHandoff)
                self.assertEqual(attempts[-1].source, source)
                expected_record = cast(dict[str, object], json.loads(before[0]))
                expected_record["rows"] = [expected.to_json() if item["id"] == old.id else item
                                           for item in cast(list[dict[str, object]], expected_record["rows"])]
                self.assertEqual(cast(object, json.loads(self.staff_file.read_bytes())), expected_record)
                self.assertEqual(inbox.read_bytes(), held_messages)
                self.assertEqual(session_staff.worker_directory(staff.snapshot(), old.id), tree)
                saved = self.staff_state()
                with redirect_stdout(io.StringIO()) as output:
                    allowed = worker_admission.admit(old.name, allowed.run, reference=old.id)
                    repeated = worker_admission.switch_worker(allowed, destination,
                        start=start, dispatch=dispatch, cleanup=partial(record_destination_stop, cleaned), request="stable-assignment")
                self.assertEqual(repeated.row, result.row)
                self.assertEqual(output.getvalue().strip(), "unchanged")
                self.assertEqual(self.staff_state(), saved)
                self.assertEqual(inbox.read_bytes(), held_messages)
                self.assertEqual(events, ["stop", "start", *(["dispatch"] * (2 if interrupted else 1))])

    def test_default_switch_request_reuses_the_published_destination_after_fresh_admission(self) -> None:
        host = fake_unit_host.environment(self.root)
        Path(host["HERDR_PROC"]).mkdir(exist_ok=True)
        _ = Path(host["FAKE_HERDR_RESPONSES"]).write_text(json.dumps({
            "default": {"code": 0, "stdout": json.dumps({"result": {"panes": []}})},
            "--session default session list --json": {"code": 0, "stdout": json.dumps({"sessions": []})},
        }))
        cases: tuple[tuple[Literal["claude", "codex"], Literal["claude", "codex"], bool], ...] = (
            ("claude", "codex", True), ("claude", "codex", False),
            ("codex", "claude", True), ("codex", "claude", False),
        )
        for family, destination, deferred in cases:
            with self.subTest(family=family, deferred=deferred), mock.patch.dict(os.environ, host):
                source, _, _ = self.source(family)
                assert isinstance(source.slot, worker_admission.ExistingWorkerSlot)
                old = source.slot.row
                run = source.run / ("prime" if deferred else "dispatch")
                run.mkdir()
                allowed = worker_admission.admit(old.name, run, reference=old.id)
                created: list[str] = []
                dispatched: list[str] = []
                cleaned: list[str] = []

                def start(handoff: worker_admission.FamilyHandoff) -> str:
                    if not created:
                        self.assertIsInstance(handoff, worker_admission.TranscriptHandoff)
                    intent = worker_admission.dispatch_record(allowed.run, allowed.name)
                    self.assertTrue(intent.assignment_id)
                    self.assertEqual(intent.state, worker_admission.SwitchState.CREATION_INTENT_RECORDED)
                    identity = fixture_runtime_id(f"retry-{family}-{deferred}-{len(created)}")
                    fixture_session(identity, staff.CodexBackend(self.root / "retry-codex")
                                    if destination == "codex" else staff.ClaudeBackend())
                    created.append(identity)
                    return identity

                def dispatch(published: worker_admission.PublishedWorker) -> worker_admission.SwitchState:
                    self.assertEqual(staff.by_id(old.id), published.row)
                    dispatched.append(published.row.current_session)
                    if len(dispatched) == 1:
                        raise OSError("interrupted after publication")
                    return worker_admission.SwitchState.ASSIGNMENT_ACCEPTED

                with self.assertRaisesRegex(OSError, "interrupted after publication"):
                    _ = worker_admission.switch_worker(allowed, destination, start=start,
                        dispatch=worker_admission.DispatchOwner.TURN_SUBMISSION if deferred else dispatch, cleanup=partial(record_destination_stop, cleaned))
                    raise OSError("interrupted after publication")
                published = staff.by_id(old.id)
                assert published is not None
                self.assertEqual(published.current_session, created[0])
                self.assertEqual(session_staff.worker_family(staff.snapshot(), old.id), destination)
                intent = worker_admission.dispatch_record(allowed.run, allowed.name)
                allowed = worker_admission.admit(old.name, run, reference=old.id)
                result = worker_admission.switch_worker(allowed, destination, start=start,
                    dispatch=worker_admission.DispatchOwner.TURN_SUBMISSION if deferred else dispatch, cleanup=partial(record_destination_stop, cleaned))
                self.assertEqual(created, [published.current_session])
                self.assertEqual(result.row, published)
                self.assertEqual(worker_admission.dispatch_record(allowed.run, allowed.name).assignment_id, intent.assignment_id)
                self.assertEqual(worker_admission.dispatch_record(allowed.run, allowed.name).state, worker_admission.SwitchState.CREATION_INTENT_RECORDED if deferred
                                 else worker_admission.SwitchState.ASSIGNMENT_ACCEPTED)
                self.assertEqual(dispatched, [] if deferred else [published.current_session] * 2)
                self.assertEqual(cleaned, [])

    def test_a_published_switch_retries_dispatch_with_the_original_extract(self) -> None:
        allowed, source, _ = self.source("claude")
        assert isinstance(allowed.slot, worker_admission.ExistingWorkerSlot)
        old = allowed.slot.row
        identity = fixture_runtime_id("dispatch-retry")
        starts: list[str] = []
        attempts: list[worker_admission.FamilyHandoff] = []

        def start(handoff: worker_admission.FamilyHandoff) -> str:
            self.assertIsInstance(handoff, worker_admission.TranscriptHandoff)
            fixture_session(identity, staff.CodexBackend(self.root / "destination"))
            starts.append(identity)
            return identity

        def dispatch(published: worker_admission.PublishedWorker) -> worker_admission.SwitchState:
            self.assertEqual(staff.by_id(old.id), published.row)
            attempts.append(published.handoff)
            if len(attempts) == 1:
                raise OSError("dispatch interrupted")
            return worker_admission.SwitchState.ASSIGNMENT_ACCEPTED

        with mock.patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning(old.current_session)):
            with self.assertRaisesRegex(OSError, "dispatch interrupted"):
                _ = worker_admission.switch_worker(allowed, "codex", start=start, dispatch=dispatch, cleanup=partial(record_destination_stop, starts))
            _ = worker_admission.switch_worker(allowed, "codex", start=start, dispatch=dispatch, cleanup=partial(record_destination_stop, starts))
        self.assertEqual(starts, [identity])
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        assert isinstance(attempts[1], worker_admission.TranscriptHandoff)
        self.assertEqual(attempts[1].source, source)

    def test_failed_creation_or_publication_dispatches_nothing_and_preserves_current_session(self) -> None:
        families: tuple[Literal["claude", "codex"], ...] = ("claude", "codex")
        for family in families:
            for failure, retained in (("creation", False), ("publication", False),
                                      ("publication", True), ("native-proof", False), ("native-proof", True), ("interrupt", True)):
                with self.subTest(family=family, failure=failure, retained=retained):
                    allowed, _, _ = self.source(family, worker_name=f"failed-{failure}-{retained}")
                    assert isinstance(allowed.slot, worker_admission.ExistingWorkerSlot)
                    old = allowed.slot.row
                    destination = "codex" if family == "claude" else "claude"
                    identity = fixture_runtime_id(f"failed-{family}-{failure}-{retained}")
                    before = self.staff_file.read_bytes()
                    events: list[str] = []
                    launched: list[str] = []
                    cleaned: list[str] = []
                    cleanup_attempts: list[str] = []

                    def start(handoff: worker_admission.FamilyHandoff) -> str:
                        self.assertIsInstance(handoff, worker_admission.TranscriptHandoff)
                        if failure == "creation":
                            raise OSError("destination creation failed")
                        launched.append(identity)
                        if failure == "native-proof":
                            raise ValueError("native proof interrupted")
                        if failure == "interrupt":
                            raise KeyboardInterrupt("native proof interrupted")
                        return identity

                    def dispatch(published: worker_admission.PublishedWorker) -> worker_admission.SwitchState:
                        events.append("dispatch:" + published.row.current_session + str(type(published.handoff)))
                        return worker_admission.SwitchState.ASSIGNMENT_ACCEPTED

                    def publish(old_session: str, new_session: str) -> staff.StaffRow:
                        self.assertEqual((old_session, new_session), (old.current_session, identity))
                        raise staff.StaffUnreadable("publication failed")

                    def cleanup(proved: str) -> worker_admission.CleanupOutcome:
                        cleanup_attempts.append(proved)
                        if not launched:
                            return worker_admission.NoDestinationToStop()
                        if retained:
                            return worker_admission.DestinationRetained("w1:destination", "native identity is unproved")
                        self.assertEqual(proved, "" if failure == "native-proof" else identity)
                        cleaned.extend(launched)
                        return worker_admission.DestinationStopped()

                    expected_error = (KeyboardInterrupt if failure == "interrupt"
                                      else worker_admission.AdmissionRefused if retained or failure == "publication"
                                      else ValueError if failure == "native-proof" else OSError)
                    with (mock.patch.object(stop_resume, "stop", return_value=stop_resume.Stopped(old.current_session, 987654)),
                          mock.patch.object(staff, "update_current_session", side_effect=publish)):
                        with self.assertRaises(expected_error) as refused:
                            _ = worker_admission.switch_worker(allowed, destination, start=start,
                                dispatch=dispatch, cleanup=cleanup)
                    self.assertEqual(events, [])
                    self.assertEqual(cleanup_attempts, [identity] if failure == "publication" else [""])
                    self.assertEqual(cleaned, [identity] if failure != "creation" and not retained else [])
                    self.assertEqual(staff.by_id(old.id), old)
                    self.assertEqual(self.staff_file.read_bytes(), before)
                    if retained and failure != "interrupt":
                        self.assertIn("w1:destination", str(refused.exception))
                        self.assertIn("native identity is unproved", str(refused.exception))

    def test_competing_switch_cannot_start_or_dispatch_a_second_destination(self) -> None:
        _ = self.staff_config(lock_seconds=0.1)
        allowed, _, _ = self.source("claude")
        assert isinstance(allowed.slot, worker_admission.ExistingWorkerSlot)
        old = allowed.slot.row
        identity = fixture_runtime_id("winner")
        events: list[str] = []

        def start(handoff: worker_admission.FamilyHandoff) -> str:
            self.assertIsInstance(handoff, worker_admission.TranscriptHandoff)
            program = '''import sys
from pathlib import Path
from scripts.production import staff, worker_admission as admission
row = staff.local_snapshot().by_id(staff.StaffId(sys.argv[1]))
assert row is not None
allowed = admission.WorkerStartAllowed(row.name, row.parent.id, Path(sys.argv[2]), admission.ExistingWorkerSlot(row))
def unexpected(*args):
    print("second destination received work")
    raise SystemExit(9)
try:
    admission.switch_worker(allowed, "codex", start=unexpected, dispatch=unexpected, cleanup=unexpected)
except admission.AdmissionRefused as error:
    print(error)
    raise SystemExit(2)
'''
            environment = staff.child_environment(os.environ)
            contender = subprocess.run([str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", program, old.id, str(allowed.run)],
                env=environment, cwd=CHECKOUT, capture_output=True, text=True,
                check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(contender.returncode, 2, contender.stdout + contender.stderr)
            self.assertIn("another operation", contender.stdout + contender.stderr)
            fixture_session(identity, staff.CodexBackend(self.root / "destination-codex"))
            return identity

        def dispatch(published: worker_admission.PublishedWorker) -> worker_admission.SwitchState:
            self.assertEqual(staff.by_id(old.id), published.row)
            self.assertIsInstance(published.handoff, worker_admission.TranscriptHandoff)
            events.append(published.row.current_session)
            return worker_admission.SwitchState.ASSIGNMENT_ACCEPTED

        with mock.patch.object(stop_resume, "stop", return_value=stop_resume.Stopped(old.current_session, 987654)):
            _ = worker_admission.switch_worker(allowed, "codex", start=start,
                dispatch=dispatch, cleanup=partial(record_destination_stop, events))
        self.assertEqual(events, [identity])

    def test_missing_claude_transcript_is_empty_but_missing_codex_transcript_is_unavailable(self) -> None:
        for family in ("claude", "codex"):
            with self.subTest(family=family):
                allowed, source, _ = self.source(family)
                assert isinstance(allowed.slot, worker_admission.ExistingWorkerSlot)
                row = allowed.slot.row
                backend = staff.backend(row)
                assert isinstance(backend, (staff.ClaudeBackend, staff.CodexBackend))
                source.unlink()
                entries = worker_admission.conversation_entries(row, backend, set())
                if family == "claude":
                    self.assertEqual(list(entries), [])
                else:
                    with self.assertRaisesRegex(ValueError, "no source transcript found"):
                        _ = list(entries)
                self.assertFalse(source.exists())

    def test_missing_transcript_allows_dispatch_but_failed_stop_preserves_the_source(self) -> None:
        for failure in ("stop", "unresolved", "transcript"):
            with self.subTest(failure=failure):
                allowed, source, _ = self.source("claude")
                assert isinstance(allowed.slot, worker_admission.ExistingWorkerSlot)
                old = allowed.slot.row
                source.unlink()
                before = self.staff_file.read_bytes()
                identity = fixture_runtime_id("missing-evidence-destination")
                events: list[str] = []

                def start(handoff: worker_admission.FamilyHandoff) -> str:
                    self.assertIsInstance(handoff, worker_admission.TranscriptUnavailable)
                    fixture_session(identity, staff.CodexBackend(self.root / "destination"))
                    events.append("start")
                    return identity

                def dispatch(published: worker_admission.PublishedWorker) -> worker_admission.SwitchState:
                    self.assertEqual(staff.by_id(old.id), published.row)
                    self.assertIsInstance(published.handoff, worker_admission.TranscriptUnavailable)
                    events.append("dispatch")
                    return worker_admission.SwitchState.ASSIGNMENT_ACCEPTED

                stopped = (stop_resume.StopFailed(old.current_session, "source identity changed")
                           if failure == "stop" else stop_resume.SessionNotFound(old.id) if failure == "unresolved"
                           else stop_resume.NotRunning(old.current_session))
                with (mock.patch.object(stop_resume, "stop", return_value=stopped),
                      redirect_stderr(io.StringIO()) as errors):
                    if failure != "transcript":
                        reason = "source identity changed" if failure == "stop" else "could not resolve the staff reference"
                        with self.assertRaisesRegex(worker_admission.AdmissionRefused, reason) as refusal:
                            _ = worker_admission.switch_worker(allowed, "codex", start=start,
                                dispatch=dispatch, cleanup=partial(record_destination_stop, events))
                        if failure == "stop":
                            self.assertIn("source identity changed", str(refusal.exception))
                    else:
                        _ = worker_admission.switch_worker(allowed, "codex", start=start,
                            dispatch=dispatch, cleanup=partial(record_destination_stop, events))
                if failure != "transcript":
                    self.assertEqual(events, [])
                    self.assertEqual(self.staff_file.read_bytes(), before)
                else:
                    self.assertEqual(events, ["start", "dispatch"])
                    self.assertEqual(staff.by_id(old.id), replace(old, current_session=staff.StaffId(identity),
                        home=staff.SessionHome(self.root / "destination")))
                self.assertEqual(errors.getvalue().count("transcript extract:"), 1)


class ClaudeChildAdmissionTests(StaffTestCase):

    def turn(self, row: staff.StaffRow, run: Path, prompt: Path) -> claude_worker.ClaudeTurn:
        sender = self.root / 'send.py'
        write_text_atomic(sender, "print('SENT: fixture')\n")
        binary = self.root / 'claude'
        write_text_atomic(binary, f"#!{sys.executable}\nraise SystemExit('Unexpected Claude start')\n")
        binary.chmod(0o700)
        environment = {**os.environ, 'CLAUDE_BIN': str(binary), 'CLAUDE_WORKER_SEND_SCRIPT': str(sender)}
        return claude_worker.ClaudeTurn(row.name, run, self.root, prompt, run / 'summary', run / 'log', '', '', '', row.id, False, environment)

    def test_claude_retry_without_a_transcript_keeps_the_session_and_delivers_the_saved_handoff(self) -> None:
        runner = fixture_member('showrunner', name='sdlc')
        unit = fixture_member('unit', name='models', parent=runner.id)
        native = staff.native_id(fixture_runtime_id('published-claude-without-transcript'))
        row = staff.ensure_worker(native, 'impl', unit.id)
        registry = Path(os.environ['NOTIFIER_SESSIONS_DIR']) / f'{os.getpid()}.json'
        write_text_atomic(registry, json.dumps({'pid': os.getpid(), 'sessionId': native, 'name': row.name, 'messagingSocketPath': '', 'procStart': sessions.process_start(os.getpid()), 'updatedAt': 1}))
        run = self.root / 'published-retry'
        run.mkdir()
        prompt = run / 'prompt.md'
        write_text_atomic(prompt, 'Complete the assignment after the family switch.')
        source = run / 'source.jsonl'
        write_text_atomic(source, 'Source conversation before the switch.\n')
        extract = worker_admission.handoff_path(run, row)
        write_text_atomic(extract, f'{worker_admission.HANDOFF_SOURCE_PREFIX}{source}\nSaved source conversation.\n')
        allowed = worker_admission.WorkerStartAllowed(row.name, unit.id, run, worker_admission.ExistingWorkerSlot(row))
        worker_admission.record_dispatch(allowed, worker_admission.assignment_id(prompt), worker_admission.SwitchState.DISPATCH_IN_FLIGHT)
        before = self.staff_file.read_bytes()
        self.assertEqual(sessions.transcript_locations(native), [])
        result = claude_worker.open_worker(self.turn(row, run, prompt))
        self.assertIsInstance(result, claude_worker.Delivered)
        assert isinstance(result, claude_worker.Delivered)
        self.assertEqual(result.native_id, row.current_session)
        prepared = (run / f'{row.id}.opening.md').read_text()
        self.assertIn(prompt.read_text(), prepared)
        self.assertLess(prepared.index(str(extract)), prepared.index(prompt.read_text()))
        self.assertEqual(self.staff_file.read_bytes(), before)
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(worker_admission.dispatch_record(allowed.run, allowed.name).state, worker_admission.SwitchState.ASSIGNMENT_ACCEPTED)

    def test_claude_retry_reports_one_unknown_dispatch_state_and_completes_dispatch(self) -> None:
        unit, row = self.tree()[1:]
        run = self.root / 'retry'
        run.mkdir()
        prompt = run / 'prompt.md'
        write_text_atomic(prompt, 'Complete the retry assignment.')
        source = transcript_fixture(row, staff.ClaudeBackend())[0]
        write_text_atomic(worker_admission.handoff_path(run, row), f'{worker_admission.HANDOFF_SOURCE_PREFIX}{source}\n')
        write_text_atomic(worker_admission.switch_record_path(run, row.name), json.dumps({'staff_id': row.id, 'assignment_id': worker_admission.assignment_id(prompt), 'dispatch_state': 'invalid'}))
        with redirect_stderr(io.StringIO()) as errors:
            result = claude_worker.open_worker(self.turn(row, run, prompt))
        self.assertIsInstance(result, claude_worker.Delivered)
        assert isinstance(result, claude_worker.Delivered)
        self.assertEqual(result.native_id, row.current_session)
        self.assertEqual(errors.getvalue().splitlines(), [f"anomaly: {row.name}: unknown dispatch_state 'invalid'; using NO_RECORD"])
        allowed = worker_admission.WorkerStartAllowed(row.name, unit.id, run, worker_admission.ExistingWorkerSlot(row))
        self.assertEqual(worker_admission.dispatch_record(allowed.run, allowed.name).state, worker_admission.SwitchState.ASSIGNMENT_ACCEPTED)

    def test_uncertain_claude_dispatch_requires_readable_evidence_before_resending(self) -> None:
        unit, row = self.tree()[1:]
        for case, torn, matching in (('matched', True, True), ('unknown', True, False), ('absent', False, False)):
            with self.subTest(case=case):
                run = self.root / case
                run.mkdir()
                prompt = run / 'prompt.md'
                write_text_atomic(prompt, 'Complete the private assignment.')
                source = transcript_fixture(row, staff.ClaudeBackend())[0]
                text = prompt.read_text() if matching else 'An unrelated assignment.'
                write_text_atomic(source, ('{"torn":\n' if torn else '') + json.dumps({'type': 'user', 'message': {'role': 'user', 'content': text}}) + '\n')
                write_text_atomic(worker_admission.handoff_path(run, row), f'{worker_admission.HANDOFF_SOURCE_PREFIX}{source}\n')
                allowed = worker_admission.WorkerStartAllowed(row.name, unit.id, run, worker_admission.ExistingWorkerSlot(row))
                worker_admission.record_dispatch(allowed, worker_admission.assignment_id(prompt), worker_admission.SwitchState.DISPATCH_IN_FLIGHT)
                before = (self.staff_file.read_bytes(), source.read_bytes())
                refused = case == 'unknown'
                with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                    result = claude_worker.open_worker(self.turn(row, run, prompt))
                output, errors = (out.getvalue(), err.getvalue())
                self.assertIsInstance(result, claude_worker.NotDelivered if refused else claude_worker.Delivered if case == 'absent' else claude_worker.Unchanged)
                if isinstance(result, claude_worker.NotDelivered):
                    self.assertEqual(result.code, 2)
                if refused:
                    self.assertIn('delivery is unknown', errors)
                self.assertEqual(output.splitlines(), ['unchanged'] if case == 'matched' else [])
                if case == 'absent':
                    assert isinstance(result, claude_worker.Delivered)
                    self.assertEqual(result.native_id, row.current_session)
                    opening = (run / f'{row.id}.opening.md').read_text()
                    self.assertIn(prompt.read_text(), opening)
                    self.assertLess(opening.index(str(worker_admission.handoff_path(run, row))), opening.index(str(source)))
                self.assertEqual((self.staff_file.read_bytes(), source.read_bytes()), before)
                self.assertEqual(worker_admission.dispatch_record(allowed.run, allowed.name).state, worker_admission.SwitchState.DISPATCH_IN_FLIGHT if refused else worker_admission.SwitchState.ASSIGNMENT_ACCEPTED)

    def test_staff_id_admits_without_reading_unrelated_malformed_evidence(self) -> None:
        production_membership('demo', 'models')
        parent = unit_membership('demo', 'models')
        run = self.worker_run('demo', 'models', 'director')
        for evidence in (Path(os.environ['HERDR_PANE_RECORD_DIR']) / 'agents.json', run / 'progress_history_state.json'):
            with self.subTest(evidence=evidence.name):
                evidence.parent.mkdir(parents=True, exist_ok=True)
                write_text_atomic(evidence, '{malformed unrelated evidence')
                self.assertEqual(staff.find(kind='worker', parent=parent.id), [])
                with mock.patch.dict(os.environ, {'CODEX_THREAD_ID': parent.id}):
                    allowed = worker_admission.admit('impl', run)
                    self.assertEqual(staff.find(kind='worker', parent=parent.id), [])
                    admitted = worker_admission.publish(allowed, fixture_runtime_id('published-test-worker'))
                self.assertEqual(admitted.row.parent, staff.ReportsTo(parent.id))
                self.assertEqual(staff.find(kind='worker', parent=parent.id), [admitted.row])
                self.assertEqual(evidence.read_text(), '{malformed unrelated evidence')
                evidence.unlink()
                self.assertTrue(staff.retire(admitted.row.id))

    def test_retired_unit_cannot_admit_a_worker(self) -> None:
        doc = self.production('demo', 'models')
        production_membership('demo', 'models')
        parent = unit_membership(recorded_showrunner('demo', doc).name, 'models')
        parent = staff.set_worktree(parent.id, staff.RemovedWorktree('natedev', self.root / 'gone'), expected=parent.worktree)
        run = self.worker_run('demo', 'models', 'director')
        write_text_atomic(run / 'progress_history_state.json', json.dumps({'owner_staff_id': parent.id, 'main_agent': {'family': 'claude', 'session_id': 'director'}}))
        with redirect_stderr(io.StringIO()) as errors:
            allowed = worker_admission.admit('impl', run)
        self.assertEqual(allowed.parent, parent.id)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn('retired', errors.getvalue())
        self.assertEqual(staff.find(kind='worker'), [])

"""Status discovery retains healthy units when process evidence is incomplete."""
from __future__ import annotations

from contextlib import redirect_stderr
from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
import os
import subprocess
from typing import cast, override
import json
from io import StringIO
from pathlib import Path
from unittest import mock
from uuid import uuid4

from scripts.herdr import foreground_test_support
from scripts.agents import pane_record, remote
from scripts.hooks import staff_start
from scripts.lib import process_start, unit_runs
from scripts.lib.atomic_file import write_text_atomic
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import process_table, sessions
from scripts.production import session_staff as labels, staff, staff_sources
from scripts.production.production_doc import Refusal
from scripts.production.staff_test_support import fixture_list_producer, StaffTestCase, fixture_member, fixture_runtime_id, fixture_worker, fixture_session, unit_membership
from scripts.herdr import pane_reader, herdr, launch_records, pane_launch
from scripts.herdr.test_herdr import codex_foreground_cases


class StatusDiscoveryTests(StaffTestCase):
    def test_names_select_live_rows_before_test_rows_with_the_same_names(self) -> None:
        showrunner = fixture_member("showrunner", name="show")
        unit = fixture_member("unit", name="unit", parent=showrunner.id)
        test_showrunner = replace(showrunner, id=staff.StaffId("test-show"), kind="test_showrunner",
                                  current_session=staff.StaffId("test-show-session"))
        test_unit = replace(unit, id=staff.StaffId("test-unit"), kind="test_unit",
                            current_session=staff.StaffId("test-unit-session"), parent=staff.ReportsTo(test_showrunner.id))
        members = staff.StaffSnapshot((test_showrunner, test_unit, showrunner, unit))
        sources = labels.MemberSources(())
        unit_name = labels.ObservedUnit(unit.name)
        self.assertEqual(sources.member(labels.ShowrunnerMember(showrunner.name), members), labels.MemberFound(showrunner))
        self.assertEqual(sources.member(labels.UnitMember(showrunner.name, unit.name), members), labels.MemberFound(unit))
        self.assertEqual(labels.unit_match(unit_name, members), labels.MemberFound(unit))
        for reference in (labels.LiveSession(test_unit.current_session), labels.StoredReference(test_unit.id)):
            with self.subTest(reference=reference):
                self.assertEqual(labels.unit_match(unit_name, members, reference), labels.MemberFound(test_unit))
        test_members = staff.StaffSnapshot((test_showrunner, test_unit))
        self.assertEqual(sources.member(labels.UnitMember(showrunner.name, unit.name), test_members),
                         labels.MemberFound(test_unit))

    def test_rename_to_an_unprefixed_name_preserves_pending_deliveries(self) -> None:
        _ = fixture_list_producer()
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        producer = fixture_member("test_producer", name=f"{prefix}-producer")
        _ = staff.publish_owner(producer, producer.current_session, "codex", remote.local_machine(),
                                started_at=datetime.now(timezone.utc))
        owner = staff.resolve_owner(staff.snapshot(), producer.id)
        assert isinstance(owner, staff.StaffOwner)
        reservation = staff.reserve_delivery(owner, f"{prefix}-delivery")
        assert isinstance(reservation, staff.DeliveryReservation)
        before = staff.snapshot().by_id(producer.id)
        assert before is not None
        self.assertEqual(before.pending_deliveries, {reservation.delivery_id: reservation.attempt})

        renamed = staff.rename(producer.id, f"legacy-{prefix}")

        self.assertEqual(renamed, replace(before, former_names=(*before.former_names, before.name), name=f"legacy-{prefix}"))
        record = staff.snapshot()
        self.assertEqual(record.by_id(producer.id), renamed)
        self.assertIsInstance(staff.resolve_owner(record, producer.id), staff.StaffOwner)
        self.assertTrue(staff.start_delivery(reservation))

    def test_retry_expires_accepted_receipts_and_unproved_starts(self) -> None:
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "staff.conf",
                                 "# range: 1..\ndelivery_receipt_days=7\n")
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        producer = fixture_member("test_producer", name=f"{prefix}-producer")
        began = datetime(2026, 12, 6, tzinfo=timezone.utc)
        _ = staff.publish_owner(producer, producer.current_session, "codex", "natedev", started_at=began)
        owner = staff.resolve_owner(staff.snapshot(), producer.id)
        assert isinstance(owner, staff.StaffOwner)

        class DeliveryClock(datetime):
            current: datetime = began

            @classmethod
            @override
            def now(cls, tz: tzinfo | None = None) -> datetime:
                return cls.current.astimezone(tz) if tz is not None else cls.current.replace(tzinfo=None)

        with mock.patch.object(staff, "datetime", DeliveryClock):
            for proof in ("accepted", "unproved"):
                with self.subTest(proof=proof):
                    DeliveryClock.current = began
                    key = f"{prefix}-{proof}"
                    attempt = staff.reserve_delivery(owner, key)
                    assert isinstance(attempt, staff.DeliveryReservation)
                    self.assertTrue(staff.start_delivery(attempt))
                    if proof == "accepted":
                        self.assertTrue(staff.mark_delivery_proof(attempt, proof))
                        self.assertTrue(staff.confirm_delivery(attempt))
                        self.assertTrue(staff.delivery_recorded(producer.id, key))
                        self.assertIsInstance(staff.reserve_delivery(owner, key), staff.DeliveryRecorded)
                    else:
                        self.assertIsInstance(staff.reserve_delivery(owner, key), staff.DeliveryPending)
                    DeliveryClock.current = began + timedelta(days=8)
                    self.assertFalse(staff.delivery_recorded(producer.id, key))
                    retry = staff.reserve_delivery(owner, key)
                    assert isinstance(retry, staff.DeliveryReservation)
                    self.assertNotEqual(retry.attempt.token, attempt.attempt.token)
                    self.assertTrue(staff.start_delivery(retry))
                    self.assertFalse(staff.mark_delivery_proof(attempt, "accepted"))
                    self.assertTrue(staff.mark_delivery_proof(retry, "accepted"))
                    self.assertTrue(staff.confirm_delivery(retry))
                    self.assertTrue(staff.delivery_recorded(producer.id, key))

    def test_owner_publication_keeps_native_routes_and_delivery_receipts(self) -> None:
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "staff.conf",
                                 "# range: 1..\ndelivery_receipt_days=7\n")
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        producer = fixture_member("test_producer", name=f"{prefix}-producer")
        replacement = staff.native_id(fixture_runtime_id(f"{prefix}-successor"))
        started = datetime(2026, 12, 6, tzinfo=timezone.utc)
        self.assertEqual(staff.resolve_owner(staff.snapshot(), producer.id), staff.LegacyOwner(producer))

        def save_fence(row: staff.StaffRow) -> staff.StaffRow:
            ownership = row.ownership
            assert isinstance(ownership, staff.RecordedOwnership)
            fenced = replace(row, ownership=replace(ownership, fenced=True))
            _ = self.write_document({"schema": 2, "rows": [fenced.to_json()]})
            return fenced

        first = staff.publish_owner(producer, producer.current_session, "claude", "natedev", started_at=started)
        current = staff.resolve_owner(staff.snapshot(), producer.id)
        assert isinstance(current, staff.StaffOwner)
        self.assertEqual(current.native_address, f"session:{producer.current_session}")
        notice = staff.reserve_delivery(current, f"{prefix}-notice")
        assert isinstance(notice, staff.DeliveryReservation)
        self.assertTrue(staff.start_delivery(notice))
        self.assertTrue(staff.mark_delivery_proof(notice, "accepted"))
        self.assertTrue(staff.confirm_delivery(notice))
        delivery = f"{prefix}-reserved"
        reservation = staff.reserve_delivery(current, delivery)
        assert isinstance(reservation, staff.DeliveryReservation)
        self.assertTrue(staff.start_delivery(reservation))
        saved_start = staff.by_id(producer.id)
        assert saved_start is not None
        started_delivery = replace(reservation, attempt=saved_start.pending_deliveries[delivery])
        self.assertEqual(started_delivery.attempt.phase, staff.DeliveryPhase.STARTED)
        self.assertIsInstance(started_delivery.attempt.started_at, datetime)
        prepared_id = f"{prefix}-prepared"
        prepared = staff.reserve_delivery(current, prepared_id)
        assert isinstance(prepared, staff.DeliveryReservation)
        with self.machine("mac"):
            with self.assertRaisesRegex(staff.StaffRefused, "fence the current owner"):
                _ = staff.publish_owner(first, replacement, "codex", "mac", started_at=started)
        latest = staff.by_id(producer.id)
        assert latest is not None
        fenced = save_fence(latest)
        self.assertIsInstance(staff.resolve_owner(staff.snapshot(), producer.id), staff.OwnerFenced)
        with self.assertRaisesRegex(staff.StaffRefused, "owner changed"):
            _ = staff.publish_owner(first, replacement, "codex", "mac", started_at=started)

        moved_at = started + timedelta(minutes=5)
        with self.machine("mac"):
            successor = staff.publish_owner(fenced, replacement, "codex", "mac", started_at=moved_at)
        record = staff.snapshot()
        actual = staff.resolve_owner(record, producer.id)
        assert isinstance(actual, staff.StaffOwner)
        self.assertEqual(actual.row.pending_deliveries[delivery].generation, current.generation)
        self.assertEqual(actual.native_address, f"codex:{replacement}")
        self.assertEqual(actual.host, "mac")
        self.assertGreater(actual.generation, current.generation)
        self.assertEqual(actual.parent, producer.parent)
        self.assertIsInstance(staff.resolve_native_owner(record, producer.current_session), staff.OwnerUnproved)
        self.assertEqual(staff.resolve_native_owner(record, replacement), actual)
        with self.assertRaisesRegex(staff.StaffRefused, "owner changed"):
            staff.require_current_owner(current)
        self.assertTrue(staff.delivery_recorded(producer.id, f"{prefix}-notice"))
        with self.machine("mac"):
            self.assertEqual(staff.reserve_delivery(actual, f"{prefix}-notice"), staff.DeliveryRecorded())
            self.assertEqual(staff.reserve_delivery(actual, delivery), staff.DeliveryPending(started_delivery))
            self.assertFalse(staff.confirm_delivery(reservation))
            self.assertFalse(staff.release_delivery(reservation))
            self.assertEqual(staff.reserve_delivery(actual, delivery), staff.DeliveryPending(started_delivery))
            self.assertTrue(staff.mark_delivery_proof(reservation, "accepted"))
            self.assertFalse(staff.mark_delivery_proof(reservation, "rejected"))
            accepted = staff.reserve_delivery(actual, delivery)
            assert isinstance(accepted, staff.DeliveryPending)
            self.assertEqual(accepted.reservation.attempt.proof, "accepted")
            for mismatched in (replace(reservation.attempt, token=uuid4().hex),
                               replace(reservation.attempt, generation=actual.generation)):
                self.assertFalse(staff.confirm_delivery(replace(reservation, attempt=mismatched)))
            self.assertFalse(staff.release_delivery(accepted.reservation))
            self.assertTrue(staff.confirm_delivery(accepted.reservation))
            self.assertEqual(staff.reserve_delivery(actual, delivery), staff.DeliveryRecorded())
            self.assertFalse(staff.start_delivery(prepared))
            successor_prepared = staff.reserve_delivery(actual, prepared_id)
            assert isinstance(successor_prepared, staff.DeliveryReservation)
            self.assertFalse(staff.start_delivery(prepared))
            self.assertTrue(staff.start_delivery(successor_prepared))
            self.assertFalse(staff.confirm_delivery(successor_prepared))
            self.assertFalse(staff.release_delivery(successor_prepared))
            self.assertTrue(staff.mark_delivery_proof(successor_prepared, "accepted"))
            self.assertTrue(staff.confirm_delivery(successor_prepared))
            retry_id = f"{prefix}-rejected"
            rejected = staff.reserve_delivery(actual, retry_id)
            assert isinstance(rejected, staff.DeliveryReservation)
            self.assertTrue(staff.start_delivery(rejected))
            self.assertTrue(staff.mark_delivery_proof(rejected, "rejected"))
            self.assertFalse(staff.confirm_delivery(rejected))
            self.assertTrue(staff.release_delivery(rejected))
            retry = staff.reserve_delivery(actual, retry_id)
            assert isinstance(retry, staff.DeliveryReservation)
            self.assertFalse(staff.confirm_delivery(rejected))
            self.assertTrue(staff.start_delivery(retry))
            self.assertFalse(staff.confirm_delivery(retry))
            self.assertFalse(staff.release_delivery(retry))
            self.assertTrue(staff.mark_delivery_proof(retry, "accepted"))
            self.assertTrue(staff.confirm_delivery(retry))
        self.assertEqual(actual.row.owner_receipts, (
            staff.OwnerReceipt(producer.id, producer.current_session, "claude", "natedev", started),
            staff.OwnerReceipt(producer.id, replacement, "codex", "mac", moved_at),
        ))
        stopped = replace(successor, exited=staff.Exited(moved_at.isoformat(), prefix, "fixture stop"))
        self.assertEqual(staff.resolve_owner(staff.StaffSnapshot((stopped,)), producer.id),
                         staff.OwnerStopped(replace(actual, row=stopped), f"{producer.id}: owner is stopped"))
        _ = staff.set_hold(producer.id, stopped.exited)
        stopped_owner = staff.resolve_owner(staff.snapshot(), producer.id)
        assert isinstance(stopped_owner, staff.OwnerStopped)
        fenced_stopped = save_fence(stopped_owner.owner.row)
        self.assertIsInstance(staff.resolve_owner(staff.snapshot(), producer.id), staff.OwnerFenced)
        restarted = staff.publish_owner(fenced_stopped, producer.current_session, "claude", "natedev",
                                        started_at=moved_at + timedelta(minutes=1))
        self.assertEqual(restarted.ownership, staff.RecordedOwnership(actual.generation + 1, "claude", "natedev"))
        self.assertEqual(restarted.current_session, producer.current_session)
        self.assertIsInstance(staff.resolve_owner(staff.snapshot(), producer.id), staff.StaffOwner)

    def test_legacy_producer_uses_the_base_route_with_saved_owner_fields(self) -> None:
        producer = fixture_member("producer", name="legacy-owner-fields")
        successor = staff.native_id(fixture_runtime_id("legacy-owner-fields-successor"))
        started = datetime.now(timezone.utc)
        for proof in ({}, {"owner_generation": 4, "family": "codex", "host": "mac", "owner_fence": True},
                      {"owner_generation": 4}):
            with self.subTest(proof=proof):
                _ = self.write_document({"schema": 2, "rows": [{**producer.to_json(), **proof}]})
                before = self.staff_state()
                record = staff.snapshot()
                saved = record.by_id(producer.id)
                assert saved is not None
                self.assertEqual(staff.resolve_owner(record, producer.id), staff.LegacyOwner(saved))
                self.assertEqual(staff.resolve_native_owner(record, producer.current_session), staff.LegacyOwner(saved))
                self.assertEqual(staff.publish_owner(saved, saved.current_session, "codex", "natedev",
                                                     started_at=started), saved)
                self.assertEqual(self.staff_state(), before)
                moved = staff.update_current_session(producer.current_session, successor)
                self.assertEqual(moved, replace(saved, current_session=successor))
                self.assertEqual(staff.resolve_native_owner(staff.snapshot(), successor), staff.LegacyOwner(moved))

    def test_worker_row_with_old_document_job_fields_is_readable(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        runner = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        unit = fixture_member("test_unit", name=f"{prefix}-unit", parent=runner.id)
        worker = fixture_worker(f"{prefix}-designer", unit.id)
        old_job = {"job_id": f"{prefix}-job", "role": "designer", "owner_generation": 1}
        for job in (old_job, {**old_job, "owner_generation": 0}):
            with self.subTest(job=job):
                rows = [runner.to_json(), unit.to_json(), {**worker.to_json(), "job_binding": job}]
                _ = self.write_document({"schema": 2, "rows": rows})
                record = staff.snapshot()
                saved = record.by_id(worker.id)
                assert saved is not None
                self.assertEqual(staff.resolve_native_owner(record, worker.current_session), staff.LegacyOwner(saved))
                self.assertEqual(saved.parent, staff.ReportsTo(unit.id))

    def test_native_hooks_record_starts_for_active_producers(self) -> None:
        from scripts.message import session_records

        prefix = f"i1716-{uuid4().hex[:8]}-1"
        started = datetime(2026, 12, 6, tzinfo=timezone.utc)
        for family in ("claude", "codex"):
            with self.subTest(family=family, test_role=True):
                row = fixture_member("test_producer", name=f"{prefix}-{family}")
                with (mock.patch.object(os, "getppid", return_value=200),
                      mock.patch.object(session_records, "process_start", return_value="1234"),
                      mock.patch.object(pane_record, "process_arguments", return_value=[family]),
                      mock.patch.object(staff, "runtime_id", return_value=row.current_session),
                      mock.patch.object(staff, "session_started_at", return_value=started)):
                    staff_start.record_hook_start(row.current_session, family)
                    staff_start.record_hook_start(row.current_session, family)
                saved = staff.by_id(row.id)
                self.assertEqual(saved, replace(row, owner_receipts=(
                    staff.OwnerReceipt(row.id, row.current_session, family, remote.local_machine(), started),
                )))
            with self.subTest(family=family, test_role=False):
                legacy = fixture_member("producer", name=f"legacy-{prefix}-{family}")
                before = self.staff_state()
                with mock.patch.object(os, "getppid", side_effect=AssertionError("unexpected process walk")):
                    staff_start.record_hook_start(legacy.current_session, family)
                    staff_start.record_hook_start(legacy.current_session, family)
                self.assertEqual(self.staff_state(), before)

                exited = staff.Exited((started - timedelta(minutes=1)).isoformat(), prefix, "fixture stop")
                stopped = staff.set_hold(legacy.id, exited)
                before_rows = staff.snapshot().rows
                with (mock.patch.object(os, "getppid", return_value=200),
                      mock.patch.object(session_records, "process_start", return_value="1234"),
                      mock.patch.object(pane_record, "process_arguments", return_value=[family]),
                      mock.patch.object(staff, "runtime_id", return_value=legacy.current_session),
                      mock.patch.object(staff, "session_started_at", return_value=started)):
                    staff_start.record_hook_start(legacy.current_session, family)
                self.assertEqual(staff.snapshot().rows, tuple(
                    replace(stopped, exited=staff.Active()) if row.id == legacy.id else row for row in before_rows))

    def test_session_update_accepts_a_producer_that_awaits_legacy_removal(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        producer = fixture_member("test_producer", name=f"{prefix}-producer")
        retired = replace(producer, retirement=staff.RetiredProducer("fixture"))
        _ = self.write_document({"schema": 2, "rows": [retired.to_json()]})
        replacement = staff.native_id(fixture_runtime_id(f"{prefix}-successor"))

        updated = staff.update_current_session(producer.current_session, replacement)

        self.assertEqual(updated, replace(retired, current_session=replacement))
        self.assertEqual(staff.snapshot().all_rows, (updated,))
        self.assertEqual(staff.update_current_session(producer.current_session, replacement), updated)

    def test_showrunner_git_reads_the_linked_checkout_branch_and_main_repository(self) -> None:
        fixture = self.row_production()
        repository = fixture.doc.parents[1]
        def git(folder: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["git", "-C", str(folder), *arguments], check=True,
                                  capture_output=True, text=True)

        _ = git(repository, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "fixture")
        checkout = repository.with_name("showrunner-worktree")
        _ = git(repository, "worktree", "add", "-b", "production", str(checkout))
        document = checkout / "production.md"
        _ = document.write_text("# Production\n")
        self.assertEqual(labels.showrunner_git(document), labels.CheckoutGit(checkout, repository, "production"))
        with self.assertRaisesRegex(Refusal, "must be in a Git checkout"):
            _ = labels.showrunner_folder(repository / ".git" / "config")
        _ = git(checkout, "switch", "--detach")
        with self.assertRaisesRegex(Refusal, f"{checkout}: .*detached HEAD"):
            _ = labels.showrunner_git(document)
        with self.assertRaisesRegex(Refusal, "outside.*Git checkout"):
            _ = labels.showrunner_git(repository.with_name("outside") / "production.md")

    def test_worker_home_uses_the_recorded_account_with_shared_sessions(self) -> None:
        fixture = self.row_production()
        shared = Path.home() / ".codex" / "sessions"
        shared.mkdir(parents=True)
        numbered = Path.home() / ".codex1"
        numbered.mkdir()
        (numbered / "sessions").symlink_to(shared, target_is_directory=True)
        (shared / f"{fixture.worker.current_session}.jsonl").touch()
        row = staff.set_home(fixture.worker.id, staff.SessionHome(numbered))
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(shared.parent)}):
            self.assertEqual(labels.worker_home({"staff_id": row.id}, staff.local_snapshot()), str(numbered))

    def test_worker_directory_reports_only_unavailable_worktree_states(self) -> None:
        fixture = self.row_production()
        checkout = fixture.doc.parents[1]
        write_text_atomic(fixture.doc, "# Production\n"
                          + f"- **Repository:** `{checkout}`\n"
                          + "- **Merge branch:** `merge-from-git`\n")
        retired = replace(fixture.unit, worktree=staff.RemovedWorktree("natedev", fixture.worktree))
        unfilled = replace(fixture.unit, worktree=staff.WorktreeUnfilled())
        show_worker = replace(fixture.worker, parent=staff.ReportsTo(fixture.runner.id))
        cases = (
            ("retired-worker", (retired, fixture.worker), fixture.worker, Path.cwd(), ""),
            ("missing-parent", (fixture.worker,), fixture.worker, Path.cwd(), "staff worktree is unavailable"),
            ("unfilled-worker", (unfilled, fixture.worker), fixture.worker, Path.cwd(), "staff worktree is unavailable"),
            ("present-worker", (fixture.unit, fixture.worker), fixture.worker, fixture.worktree, ""),
            ("showrunner-worker", (fixture.runner, show_worker), show_worker, checkout, ""),
            ("retired-unit", (retired,), retired, Path.cwd(), "staff worktree is unavailable"),
        )
        before = self.staff_state()
        for state, rows, row, expected, anomaly in cases:
            with self.subTest(state=state):
                with labels.anomalies() as lines:
                    self.assertEqual(labels.worker_directory(staff.StaffSnapshot(rows), row.id), expected)
                self.assertEqual(lines, [f"anomaly: {row.id}: {anomaly}"] if anomaly else [])
        self.assertEqual(self.staff_state(), before)

        record = staff.snapshot()
        expected = labels.RowResolver(record).production_doc(fixture.unit)
        facts = labels.RowResolver(record).production_document_facts()
        with (self.machine("mac"), labels.supplied_production_facts(facts),
              mock.patch.object(subprocess, "run", side_effect=AssertionError("document fact ssh"))):
            for row in (fixture.runner, fixture.unit, fixture.worker):
                with self.subTest(kind=row.kind):
                    self.assertEqual(labels.RowResolver(record).production_doc(row), expected)
        write_text_atomic(fixture.doc, "# Changed production\n")
        current = labels.RowResolver(record).production_doc(fixture.unit)
        self.assertIsInstance(current, labels.ProductionDoc)
        assert isinstance(current, labels.ProductionDoc)
        self.assertEqual(current.text, "# Changed production\n")

    def test_run_workers_follow_the_staff_owner_without_a_roster(self) -> None:
        fixture = self.row_production()
        showrunner_worker = replace(fixture.worker, parent=staff.ReportsTo(fixture.runner.id))
        resumed_unit = replace(fixture.unit, current_session=fixture_runtime_id("resumed-run-owner"))
        rows = (fixture.runner, fixture.unit, fixture.worker)
        before = self.staff_state()
        for state, membership, expected in (
            ({"owner_staff_id": fixture.unit.id}, rows, (fixture.worker,)),
            ({"owner_staff_id": fixture.runner.id}, (*rows[:-1], showrunner_worker), (showrunner_worker,)),
            ({"owner_staff_id": fixture.unit.id}, (fixture.runner, resumed_unit, fixture.worker), (fixture.worker,)),
            ({}, rows, ()),
        ):
            with self.subTest(state=state):
                self.assertEqual(labels.run_workers(state, staff.StaffSnapshot(membership)), expected)
        self.assertEqual(self.staff_state(), before)


    def test_codex_launch_membership_keeps_its_native_environment_without_a_claude_identity(self) -> None:
        from scripts.agents import pane_record
        from scripts.agents.launch_names import LaunchNames

        fixture = self.row_production()
        launch = pane_record.launch("w1:p1", fixture.unit.id, str(fixture.worktree),
                                   {"CODEX_HOME": str(self.root / ".codex2")}, ["codex"], kind="codex")
        launch["environment"] = {"CODEX_HOME": str(cast(staff.SessionHome, pane_launch.config_home(launch)).path),
                                 "CODEX_THREAD_ID": fixture.unit.current_session, "STAFF_ID": fixture.unit.id}
        fixture_session(fixture.unit.current_session, staff.CodexBackend(self.root / ".codex2"))
        names = LaunchNames(staff.snapshot())
        before = self.staff_state()
        self.assertEqual(names.environment(launch), {
            "CODEX_HOME": str(cast(staff.SessionHome, pane_launch.config_home(launch)).path), "CODEX_THREAD_ID": fixture.unit.current_session,
        })
        self.assertEqual(self.staff_state(), before)

    def test_pane_publication_keeps_the_staff_reference_and_pane_data(self) -> None:
        fixture = self.row_production()
        entry = pane_launch.launch("w1:p1", fixture.unit.current_session, str(fixture.worktree),
            {"SHOWRUNNER_UNIT": "old"}, ["claude", "--model", "sonnet"])
        self.assertEqual(entry["environment"], {})
        entry["environment"] = {"STAFF_ID": fixture.unit.id,
            "CLAUDE_CODE_SESSION_ID": fixture.unit.current_session, "ENABLE_TOOL_SEARCH": "true"}
        entry["pid"], entry["proc_start"] = 123, "start"
        path = self.root / "panes.json"
        pane_launch.write(path, entry)
        saved = launch_records.read_strict(path)["w1:p1"]
        self.assertEqual(saved, {**{field: value for field, value in entry.items()
            if field not in {"session_id", "name", "cwd", "kind", "config_dir"}}, "staff_id": fixture.unit.id})
        self.assertEqual(entry["session_id"], fixture.unit.current_session)

    def test_record_membership_derives_staff_marks_only_at_launch(self) -> None:
        from scripts.agents import pane_record
        from scripts.agents.launch_names import LaunchNames

        fixture = self.row_production()
        entry = pane_launch.launch("w1:p1", fixture.unit.current_session, str(fixture.worktree),
            {}, ["claude", "--model", "sonnet"])
        fixture_session(fixture.unit.current_session, staff.ClaudeBackend())
        with mock.patch.object(pane_record, "launches", return_value=[]):
            saved = labels.record_membership(entry)
            self.assertEqual(saved, entry)
            self.assertEqual(LaunchNames(staff.snapshot()).environment(saved),
                             {"CLAUDE_CODE_SESSION_ID": fixture.unit.current_session})

    def test_repair_removes_saved_staff_marks_and_keeps_pane_data(self) -> None:
        from scripts.message import sessions
        from scripts.agents import pane_record

        fixture = self.row_production()
        entry = pane_launch.launch("w1:p1", fixture.unit.current_session, str(fixture.worktree),
                                  {}, ["claude", "--model", "sonnet"])
        entry["environment"] = {"CLAUDE_CODE_SESSION_ID": fixture.unit.current_session,
                                "STAFF_ID": fixture.unit.id, "ENABLE_TOOL_SEARCH": "true"}
        directory = self.root / "retained"
        path = directory / "agents.json"
        entry = pane_launch.retained_launch(entry, staff.initial_snapshot())
        write_text_atomic(path, json.dumps({"w1:p1": entry}))
        with (mock.patch.object(pane_record, "RECORD_DIR", directory),
              mock.patch.object(sessions, "running_sessions", return_value=[])):
            self.assertEqual(len(labels.repair_marks()), 1)
            saved = pane_record.read_strict("agents")["w1:p1"]
            self.assertEqual(saved, {**entry, "environment": {"ENABLE_TOOL_SEARCH": "true"}})
            self.assertEqual(labels.repair_marks(), [])

    def test_repair_preserves_the_retained_codex_launch_in_both_process_orders(self) -> None:
        from scripts.agents import pane_record
        from scripts.message import sessions

        parent = unit_membership("build", "parent")
        child = unit_membership("build", "child")
        place = herdr.HerdrPlace("agents", "w1:p1")
        saved = pane_record.launch(place.pane, parent.id, str(self.root), {}, ["codex"], kind="codex")
        candidate = pane_record.launch(place.pane, child.id, str(self.root), {}, ["claude"], kind="claude")
        record = sessions.SessionRecord(pid=457, sessionId=child.id, name="child", procStart="1",
                                        updatedAt=1, messagingSocketPath="", tmux="", formerNames=[])
        processes = [herdr.HerdrProcess(456, place, {}, "codex", str(self.root)),
                     herdr.HerdrProcess(457, place, {}, "claude", str(self.root))]
        directory = self.root / "retained"
        path = directory / "agents.json"
        with (codex_foreground_cases(self.root) as cases,
              mock.patch.object(pane_record, "RECORD_DIR", directory),
              mock.patch.object(pane_record, "running_launch", return_value=candidate),
              mock.patch.object(sessions, "running_sessions", return_value=[record]),
              mock.patch.object(pane_reader, "herdr_places", return_value={457: place}),
              mock.patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
                  pane_reader.PaneSessionReport(parent.id), "1", {})) as native,
              mock.patch.object(pane_reader.HerdrReader, "result") as result):
            for case, order in zip(cases[:2], (processes, processes[::-1]), strict=True):
                with (self.subTest(case=case.name),
                      mock.patch.object(herdr, "herdr_processes", return_value=order)):
                    result.return_value = {"process_info": case.info}
                    pane_record.write(place.session, saved)
                    before = path.read_bytes()
                    self.assertEqual(labels.repair_marks(), [])
                    self.assertEqual(path.read_bytes(), before)

            result.return_value = {"process_info": {"foreground_processes": [
                {"pid": 457, "argv": ["claude"], "cwd": str(self.root)}]}}
            native.return_value = pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(child.id), "1", {})
            candidate.update(pid=457, proc_start="2")
            self.assertEqual(labels.repair_marks(), [])
            candidate["proc_start"] = "1"
            self.assertEqual(len(labels.repair_marks()), 1)
            self.assertEqual(pane_record.read_strict(place.session)[place.pane].get("staff_id"), child.id)

    def test_pane_parents_selects_only_local_pane_workers_from_the_record(self) -> None:
        runner = fixture_member("showrunner", name="pane-show", doc=staff.LiveDoc("natedev", self.root / "show.md"))
        selected = fixture_member("unit", name="pane", parent=runner.id,
                                  worktree=staff.PresentWorktree("natedev", self.root / "pane"))
        other = fixture_member("unit", name="other-machine", parent=runner.id,
                               worktree=staff.PresentWorktree("mac", self.root / "other"))
        empty = fixture_member("unit", name="no-workers", parent=runner.id,
                               worktree=staff.PresentWorktree("natedev", self.root / "empty"))
        children = [fixture_worker("impl", parent.id) for parent in (runner, selected, other)]
        record = staff.snapshot()
        before = self.staff_state()
        self.assertEqual({row.id for row in labels.pane_parents(record)}, {runner.id, selected.id})
        self.assertEqual({row.id for row in record.find(kind="worker")}, {child.id for child in children})
        self.assertNotIn(empty, labels.pane_parents(record))
        self.assertEqual(self.staff_state(), before)

    def test_unknown_process_identity_preserves_healthy_unit_status(self) -> None:
        from scripts.production import unit_lookup

        broken = unit_membership("show", "broken")
        healthy = unit_membership("show", "healthy")
        place = labels.Place("agents", "w1:p1")
        launch = pane_launch.NativePaneLaunch(pane_id=place.pane, session_id=broken.current_session, config_dir="", cwd="",
                            name="", model="", remote_control=False, environment={}, flags_read=True, written_at="")
        processes = [herdr.HerdrProcess(910001, place, {}, "claude", ""),
                     herdr.HerdrProcess(910002, labels.Place("agents", "w2:p1"),
                                       {"CLAUDE_CODE_SESSION_ID": healthy.current_session}, "zsh", "")]
        errors = StringIO()

        def read(*arguments: str) -> dict[str, object]:
            pid, program = (910001, "claude") if arguments[-1] == "w1:p1" else (910002, "zsh")
            return {"process_info": {"shell_pid": pid, "foreground_process_group_id": pid,
                                     "foreground_processes": [{"pid": pid, "argv": [program]}]}}

        proc = self.root / "proc"
        foreground_test_support.write_argv(proc, 910001, ["claude"])
        foreground_test_support.write_argv(proc, 910002, ["zsh"])
        with (mock.patch.dict(os.environ, {"HERDR_PROC": str(proc)}),
              mock.patch.object(herdr, "live_sessions", return_value=[{"name": "agents"}]),
              mock.patch.object(pane_reader.HerdrReader, "listed", return_value=[{"pane_id": "w1:p1"}, {"pane_id": "w2:p1"}]),
              mock.patch.object(pane_reader.HerdrReader, "result", side_effect=read),
              mock.patch.object(process_table, "snapshot", return_value={
                  910001: process_table.Process(910001, 1, "claude", "claude")}),
              mock.patch.object(herdr, "herdr_processes", return_value=processes), redirect_stderr(errors)):
            observed = unit_lookup.observed_session_labels(record=staff.snapshot(), running=[])
            grouped = labels.group_labeled_sessions(observed, record=staff.snapshot(),
                                                    sources=labels.MemberSources((launch,)))
        self.assertEqual(errors.getvalue(),
                         "anomaly: pid 910001 (claude) in herdr:agents:w1:p1: "
                         + "cannot read its thread (pid 910001: process exited); staff status may be incomplete\n")
        states = grouped.status_units("show")
        self.assertIsInstance(states["broken"].claude, labels.ClaudeUnknown)
        self.assertIsInstance(states["healthy"].claude, labels.ClaudeNotRunning)

    def test_empty_shell_does_not_hide_an_unreadable_pane_for_the_unit(self) -> None:
        row = unit_membership("show", "unit")
        place = labels.Place("agents", "w1:p1")
        candidate = labels.UnprovedPaneIdentity(frozenset({row.current_session}))
        empty = labels.LabeledSession("", labels.ClaudeNotRunning(), place,
                                      identity=candidate, empty=pane_reader.ObservedEmpty(place, 910001))
        unknown = labels.LabeledSession("", labels.ClaudeUnknown("process info denied"),
                                        labels.Place("agents", "w2:p1"), identity=candidate)
        record = staff.snapshot()
        sources = labels.MemberSources(())
        for observations in ((empty, unknown), (unknown, empty)):
            with self.subTest(observations=observations):
                report = labels.group_labeled_sessions(observations, record=record, sources=sources)
                self.assertEqual(report.checked_unit("show", row.name), labels.UnknownUnit("process info denied"))

    def _codex_without_report(self, age: int) -> labels.SessionLabelObservations:
        from scripts.production import unit_lookup

        place = labels.Place("agents", "w1:p1")
        pid = 910001
        process = herdr.HerdrProcess(pid, place, {}, "codex", "")
        started = datetime.now(timezone.utc) - timedelta(seconds=age)
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "direct.conf", "pane_agent_start_seconds=37\n")
        with (mock.patch.object(herdr, "live_sessions", return_value=[{"name": place.session}]),
              mock.patch.object(herdr, "herdr_processes", return_value=[process]),
              mock.patch.object(pane_reader.HerdrReader, "listed", return_value=[{"pane_id": place.pane}]),
              mock.patch.object(pane_reader.HerdrReader, "result", return_value={"process_info": {}}),
              mock.patch.object(pane_reader, "pane_foreground", return_value=pane_reader.ProvedCodexForeground(pid, ["codex"], "", ())),
              mock.patch.object(pane_reader, "read_foreground_pane_owner",
                                side_effect=pane_reader.CodexPaneStarting(pane_reader.StartingCodexPane(pid))),
              mock.patch.object(sessions, "process_start", return_value="1"),
              mock.patch.object(staff, "session_started_at", return_value=started)):
            return unit_lookup.observed_session_labels(running=[], probe_address=False)

    def test_unreported_codex_does_not_block_another_session_queue(self) -> None:
        from scripts.message import send
        from scripts.production import unit_lookup

        observed = self._codex_without_report(1)
        mailbox = send.ConversationRecipient("fixture", fixture_runtime_id("recipient"))
        message = send.Message(mailbox.address, "sender", "", "text", None)
        with mock.patch.object(unit_lookup, "observed_session_labels", return_value=observed):
            plan = send.relay_plan(message, sessions.RegistryRead((), ()), [], staff.StaffSnapshot(()), mailbox)
        self.assertIsInstance(plan, send.SessionIdWithoutLiveRecipient)
        candidate = replace(observed.labels[0], identity=labels.UnprovedPaneIdentity(frozenset({mailbox.conversation})))
        self.assertIsInstance(replace(observed, labels=(candidate,)).checked_conversation(mailbox.conversation),
                              labels.UnknownUnit)

    def test_unreported_codex_uses_the_configured_start_limit(self) -> None:
        for age, starting in ((36, True), (37, False), (14400, False)):
            with self.subTest(age=age):
                state = self._codex_without_report(age).labels[0].claude
                assert isinstance(state, labels.ClaudeUnknown)
                self.assertIn("Codex launch identity is unavailable", state.reason)
                self.assertEqual("pane is starting" in state.reason, starting)

    def test_unassigned_pane_is_reported_and_does_not_hide_the_absence_of_any_unit(self) -> None:
        row = unit_membership("show", "unit")
        place = labels.Place("agents", "w16:p8BX")
        reason = "pid 765588: Codex launch identity is unavailable; pane is starting"
        stray = labels.LabeledSession("", labels.ClaudeUnknown(reason), place, identity=labels.UnprovedPaneIdentity(frozenset()))
        with labels.anomalies() as lines:
            report = labels.group_labeled_sessions((stray,), record=staff.snapshot(), sources=labels.MemberSources(()))
        self.assertEqual(report.unassigned_panes, (labels.UnassignedPaneObservation(place, reason),))
        self.assertEqual(lines, [f"anomaly: {labels.place_text(place)}: cannot assign the pane to a unit: {reason}"])
        self.assertEqual(report.failures, ())
        self.assertIsInstance(report.checked_unit("show", row.name), labels.ProvedAbsentUnit)
        self.assertEqual(report.reported_unit("show", row.name), labels.UnknownUnit(reason))
        unreadable = replace(report, unreadable_pane_lists=(labels.UnreadablePaneList("agents", "pane list unreadable"),))
        self.assertEqual(unreadable.checked_unit("show", row.name), labels.UnknownUnit("pane list unreadable"))

        prefix = f"i1716-{uuid4().hex[:8]}-1"
        parent = fixture_member("test_showrunner", name=f"{prefix}-show")
        unit = fixture_member("test_unit", name=f"{prefix}-unit", parent=parent.id)
        _ = staff.publish_owner(unit, unit.current_session, "codex", remote.local_machine(),
                                started_at=datetime.now(timezone.utc))
        membership = staff.snapshot()
        owner = staff.resolve_owner(membership, unit.id)
        assert isinstance(owner, staff.StaffOwner)
        recorded = labels.retained_session_labels((), unit, parent.name, record=membership,
                                                 sources=labels.MemberSources(()))
        self.assertEqual(recorded.checked_unit(parent.name, unit.name), labels.ProvedAbsentOwner(owner=owner))
        unreadable = replace(recorded, unreadable_pane_lists=(labels.UnreadablePaneList("agents", "pane list unreadable"),))
        self.assertEqual(unreadable.checked_unit(parent.name, unit.name), labels.UnknownUnit("pane list unreadable"))

    def test_denied_thread_read_reports_only_when_the_pane_holds_staff(self) -> None:
        row = unit_membership("show", "unit")
        place = labels.Place("agents", "w2C")
        launch = pane_launch.NativePaneLaunch(pane_id=place.pane, session_id=row.current_session, config_dir="", cwd="",
                            name="", model="", remote_control=False, environment={}, flags_read=True, written_at="")
        unknown = labels.LabeledSession("", labels.ClaudeUnknown("thread read denied"), place,
                                        labels.ObservedProcess(910001, "codex"))
        for launches in ((launch,), ()):
            with (self.subTest(staff_pane=bool(launches)),
                  mock.patch.object(herdr, "shared_session", return_value=place.session),
                  mock.patch.object(pane_reader, "process_environment", return_value={}),
                  mock.patch.object(process_table, "snapshot", return_value={
                      910001: process_table.Process(910001, 1, "codex", "codex")}),
                  mock.patch.object(pane_reader, "codex_resume_thread", side_effect=PermissionError("thread read denied")),
                  labels.anomalies(staff_sources.CodexProcessThreads().check) as lines):
                grouped = labels.group_labeled_sessions([unknown], record=staff.snapshot(),
                                                        sources=labels.MemberSources(launches))
            if launches:
                self.assertEqual(lines, [f"anomaly: {labels.holder_text(unknown)}: "
                                         + "cannot read its thread (thread read denied); staff status may be incomplete"])
                self.assertIsInstance(grouped.status_units("show")[row.name].claude, labels.ClaudeUnknown)
            else:
                self.assertEqual(lines, [])
                self.assertEqual(grouped.status_units("show"), {})

    def test_exited_process_in_a_staff_pane_is_quiet_and_not_placed(self) -> None:
        row = unit_membership("show", "unit")
        place = labels.Place("agents", "w2C")
        launch = pane_launch.NativePaneLaunch(pane_id=place.pane, session_id=row.current_session, config_dir="", cwd="",
                            name="", model="", remote_control=False, environment={}, flags_read=True, written_at="")
        unknown = labels.LabeledSession("", labels.ClaudeUnknown("thread read denied"), place,
                                        labels.ObservedProcess(910001, "codex"))
        with (mock.patch.object(herdr, "shared_session", return_value=place.session),
              mock.patch.object(process_table, "snapshot", return_value={}),
              redirect_stderr(StringIO()) as errors, labels.anomalies() as lines):
            grouped = labels.group_labeled_sessions([unknown], record=staff.snapshot(),
                                                    sources=labels.MemberSources((launch,)))
        self.assertEqual(grouped.status_units("show"), {})
        self.assertEqual(lines, [])
        self.assertEqual(errors.getvalue(), "")
        unobserved = replace(unknown, process=labels.ProcessUnobserved())
        with (mock.patch.object(herdr, "shared_session", return_value=place.session),
              mock.patch.object(process_table, "snapshot") as snapshot, labels.anomalies() as lines):
            grouped = labels.group_labeled_sessions([unobserved], record=staff.snapshot(),
                                                    sources=labels.MemberSources((launch,)))
        snapshot.assert_not_called()
        self.assertIsInstance(grouped.status_units("show")[row.name].claude, labels.ClaudeUnknown)
        self.assertEqual(len(lines), 1)

    def test_unregistered_thread_in_a_unit_pane_is_quiet_and_not_placed(self) -> None:
        row = unit_membership("show", "unit")
        place = labels.Place("agents", "w2C")
        launch = pane_launch.NativePaneLaunch(pane_id=place.pane, session_id=row.current_session, config_dir="", cwd="",
                            name="", model="", remote_control=False, environment={}, flags_read=True, written_at="")
        observed = [labels.LabeledSession("", labels.ClaudeUnknown("no registered session"), place,
                    labels.ObservedProcess(910001, "codex"), labels.LiveSession(fixture_runtime_id("fake-thread"))),
                    labels.LabeledSession("", labels.ClaudeNotRunning(), place,
                    labels.ObservedProcess(910002, "zsh"), labels.LiveSession(row.current_session))]
        errors = StringIO()
        with (mock.patch.object(herdr, "shared_session", return_value=place.session), redirect_stderr(errors)):
            grouped = labels.group_labeled_sessions(observed, record=staff.snapshot(),
                                                    sources=labels.MemberSources((launch,)))
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(grouped.status_units("show"), {row.name: replace(observed[1], unit=row.name)})

    def test_unreadable_session_record_keeps_placement_and_reports_one_failure(self) -> None:
        from scripts.production import unit_lookup
        from scripts.message import sessions

        row = unit_membership("show", "unit")
        place = labels.Place("agents", "w1:p1")
        processes = [herdr.HerdrProcess(910001, place, {"CLAUDE_CODE_SESSION_ID": row.current_session}, "claude", "")]
        errors = StringIO()
        with (mock.patch.object(herdr, "live_sessions", return_value=[{"name": "agents"}]),
              mock.patch.object(herdr, "herdr_processes", return_value=processes),
              mock.patch.object(pane_reader.HerdrReader, "listed", return_value=[{"pane_id": place.pane}]),
              mock.patch("scripts.production.unit_lookup.sessions.read_registry", return_value=sessions.RegistryRead((), (self.root / "910001.json",))),
              redirect_stderr(errors), labels.anomalies() as lines):
            observed = unit_lookup.observed_session_labels(record=staff.snapshot())
            grouped = labels.group_labeled_sessions(observed, record=staff.snapshot(), sources=labels.MemberSources(()))
        self.assertIsInstance(grouped.status_units("show")[row.name].claude, labels.ClaudeUnknown)
        self.assertEqual(lines, ["anomaly: pid 910001 in herdr:agents:w1:p1: the session record of pid 910001 could not be read"])
        self.assertEqual(errors.getvalue(), "")

    def test_agent_children_select_the_agent_without_an_anomaly(self) -> None:
        row = unit_membership("show", "unit")
        row = staff.update_current_session(row.current_session, staff.native_id(fixture_runtime_id("claim-after-clear")))
        place = labels.Place("agents", "w1:p1")
        children = [labels.LabeledSession("", labels.ClaudeUnknown("child process"), place,
                    labels.ObservedProcess(910001 + index, command), labels.LiveSession(row.current_session))
                    for index, command in enumerate(("bevy_brp_mcp", "zsh", "python3", "sleep", "sh", "codex-code-mode-host"))]
        for command in ("claude", "codex"):
            with self.subTest(agent=command):
                agent = replace(children[0], process=labels.ObservedProcess(910099, command))
                errors = StringIO()
                with redirect_stderr(errors):
                    grouped = labels.group_labeled_sessions([*children, agent], record=staff.snapshot(),
                                                            sources=labels.MemberSources(()))
                self.assertEqual(errors.getvalue(), "")
                self.assertEqual(grouped.units, {"show": {row.name: replace(agent, unit=row.name)}})

    def test_morty_without_environment_identity_never_uses_the_retained_unit_launch(self) -> None:
        row = unit_membership("show", "unit")
        place = labels.Place("agents", "w2C")
        launch = pane_launch.NativePaneLaunch(pane_id=place.pane, session_id=row.current_session, config_dir="", cwd="",
                            name="", model="", remote_control=False, environment={}, flags_read=True, written_at="")
        unknown = labels.LabeledSession("", labels.ClaudeUnknown("no identity"), place,
                                        labels.ObservedProcess(198033, "codex"))
        morty = fixture_runtime_id("retained-pane-morty")
        _ = fixture_member("producer", name="morty", runtime_id=morty)
        from scripts.message import codex_daemon

        sessions = [codex_daemon.DaemonSession(morty, str(self.root), "idle")]

        with (mock.patch.object(herdr, "shared_session", return_value=place.session),
              mock.patch.object(pane_reader, "process_environment", return_value={}),
              mock.patch.object(pane_reader, "herdr_place_of", return_value=place),
              mock.patch.object(pane_reader.HerdrReader, "result", return_value={
                  "pane": {"terminal_title_stripped": "morty | idle"},
                  "process_info": {"foreground_processes": [{"pid": 198033, "argv": ["codex"]}]}}),
              mock.patch.object(codex_daemon, "loaded_sessions", return_value=sessions),
              labels.anomalies(staff_sources.CodexProcessThreads().check) as lines):
            grouped = labels.group_labeled_sessions([unknown], record=staff.snapshot(),
                                                    sources=labels.MemberSources((launch,)))
        self.assertEqual(grouped.status_units("show"), {})
        self.assertEqual(lines, [])

    def test_report_keeps_one_failure_line_per_process(self) -> None:
        errors = StringIO()
        with redirect_stderr(errors), labels.anomalies() as lines:
            labels.report_anomaly("pid 294399: session record is unreadable", pid=294399)
            labels.report_anomaly("pid 294399: owner record is unreadable", pid=294399)
            labels.report_anomaly("registry is unreadable")
        self.assertEqual(lines, ["anomaly: pid 294399: session record is unreadable",
                                 "anomaly: registry is unreadable"])
        self.assertEqual(errors.getvalue(), "")
        with redirect_stderr(errors):
            labels.report_anomaly("session record is unreadable", pid=294399)
        self.assertEqual(errors.getvalue(), "anomaly: session record is unreadable\n")

    def test_exit_report_does_not_hide_a_later_holder_failure(self) -> None:
        holder_pid, exited_pid = 3276803, 3276804
        with (mock.patch.object(process_start, "process_start", return_value=process_start.Gone()) as read,
              labels.anomalies() as lines):
            labels.report_anomaly(pane_reader.process_exit_reason(exited_pid), pid=holder_pid, exited_pid=exited_pid)
            labels.report_anomaly("session record is unreadable", pid=holder_pid)
        read.assert_called_once_with(exited_pid)
        self.assertEqual(lines, [f"anomaly: pid {holder_pid}: session record is unreadable"])

    def test_report_checks_only_the_pid_named_in_an_exit_reason(self) -> None:
        from scripts.production import unit_lookup

        foreground_pid, holder_pid = 3276803, 3276804
        place = labels.Place("agents", "w16:p437")
        info = {"foreground_processes": [{"pid": foreground_pid, "argv": ["claude"]}]}
        holder = herdr.HerdrProcess(holder_pid, place, {}, "claude", "")
        exit_reason = pane_reader.process_exit_reason(foreground_pid)
        denied = f"pid {foreground_pid}: permission denied"
        exit_failure = pane_reader.NativeRegistryChanging(exit_reason)
        cases = (
            (exit_failure, process_start.Gone(), True, (foreground_pid,), False),
            (exit_failure, process_start.Started("test"), True, (foreground_pid,), True),
            (exit_failure, process_start.Unreadable("permission denied"), True, (foreground_pid,), True),
            (exit_failure, process_start.Gone(), False, (foreground_pid,), False),
            (PermissionError(denied), process_start.Started("test"), True, (), True),
        )
        for failure, start, has_holder, probes, visible in cases:
            with self.subTest(reason=str(failure), start=type(start).__name__, has_holder=has_holder):
                holders = [holder] if has_holder else []
                starts = {foreground_pid: start, holder_pid: process_start.Gone()}
                with (foreground_test_support.process_table(self.root / "proc", info),
                      mock.patch.object(herdr, "live_sessions", return_value=[{"name": place.session}]),
                      mock.patch.object(pane_reader.HerdrReader, "listed", return_value=[{"pane_id": place.pane}]),
                      mock.patch.object(pane_reader.HerdrReader, "result", return_value={"process_info": info}),
                      mock.patch.object(herdr, "herdr_processes", return_value=holders),
                      mock.patch.object(pane_reader, "native_process", side_effect=failure),
                      mock.patch.object(process_start, "process_start", side_effect=starts.__getitem__) as read,
                      labels.anomalies() as lines):
                    observed = unit_lookup.observed_session_labels(registry=sessions.RegistryRead((), ()))
                    _ = labels.group_labeled_sessions(
                        observed, record=staff.StaffSnapshot(()), sources=labels.MemberSources(()))
                    read.assert_not_called()
                self.assertEqual(read.call_args_list, [mock.call(pid) for pid in probes])
                prefix = f"pid {holder_pid}: " if has_holder else ""
                line = f"anomaly: {prefix}{labels.place_text(place)}: cannot assign the pane to a unit: {failure}"
                self.assertEqual(lines, [line] if visible else [])

    def test_two_orphan_processes_have_separate_lines(self) -> None:
        row = replace(unit_membership("show", "unit"), parent=staff.StaffRoot())
        record = staff.StaffSnapshot((row,))
        observed = [labels.LabeledSession("", labels.ClaudeUnknown("not registered"), labels.Place("agents", "w2C"),
                    labels.ObservedProcess(pid, "codex"), labels.LiveSession(row.current_session)) for pid in (1001, 1002)]
        with labels.anomalies() as lines:
            _ = labels.group_labeled_sessions(observed, record=record, sources=labels.MemberSources(()))
        self.assertEqual(len(lines), 2)
        self.assertTrue(all("no showrunner staff parent" in line for line in lines))


class WorkerRunDiscoveryTests(StaffTestCase):
    def test_run_index_keeps_the_staff_run_without_a_worker_record(self) -> None:
        owner = unit_membership("show", "owner")
        worker = fixture_worker("worker", owner.id)
        runs = self.root / "runs"
        run = runs / "marker-run"
        run.mkdir(parents=True)
        with (mock.patch.object(unit_runs, "run_roots", return_value=(runs,)),
              mock.patch.dict(os.environ, {"UNIT_RUN_DIR": "", "PLAN_DELEGATE_BOARD_DIR": ""})):
            _ = staff.set_run(owner.id, staff.OpenRun(run))
            record = staff.local_snapshot()
            found = labels.worker_run_index(record)
            entries = labels.worker_run_entries(record, (worker,))
        self.assertEqual(found[worker.id], (run,))
        self.assertNotIn(worker.id, entries)


    def test_run_index_reads_workers_without_writing_staff(self) -> None:
        owner = unit_membership("show", "owner")
        worker = fixture_worker("worker", owner.id)
        runs = self.root / "runs"
        run = runs / "worker-run"
        run.mkdir(parents=True)
        with (mock.patch.object(unit_runs, "run_roots", return_value=(runs,)),
              mock.patch.dict(os.environ, {"UNIT_RUN_DIR": "", "PLAN_DELEGATE_BOARD_DIR": ""})):
            _ = staff.set_run(owner.id, staff.OpenRun(run))
            before = staff.record_path().read_bytes()
            found = labels.worker_run_index(staff.local_snapshot())
            after = staff.record_path().read_bytes()
        self.assertEqual(found[worker.id], (run,))
        self.assertEqual(after, before)


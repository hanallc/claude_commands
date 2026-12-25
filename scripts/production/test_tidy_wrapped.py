#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Tests for tidy_wrapped.py: only a wrapped production with no update timer loses its state files."""
from __future__ import annotations

from scripts.production.question_test_support import legacy_question_store
from scripts.copies import remote_copy_records
from scripts.console_text.test_support import accepting_console_text
from scripts.agents import remote

import json
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from collections.abc import Generator, Mapping
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import ModuleType
from typing import Literal, cast, override
from unittest import mock
from urllib.parse import urlencode

from scripts.lib import atomic_file, copy_record, models_registry, unit_runs
from scripts.lib.showrunner_state import state_root
from scripts.buildlog import record as buildlog_record
from scripts.notify import review as notify_review
from scripts.lib.cargo_output_test_support import fake_cargo_output_roots
from scripts.lib import process_supervisor
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production.staff_test_support import (
    fixture_member, fixture_runtime_id, isolated_source_readers, isolated_staff_file, source_environment,
)
from scripts.production import investigation, list_records, showrunners, staff, the_list, tidy_wrapped, update_registration
from scripts.production.production_doc import production_backup_root
from scripts.production.cli_fixture import ImmutableGitSeed, invoke_cli, process_boundary, process_boundary_for_case
from scripts.copies import copies
from scripts.copies.workspace_test_support import registered_workspace
from scripts.lib import build_folders
from scripts.copies.copies_test_support import activate_fixture_receive, copies_environment, fake_remote_removal
from scripts.copies.remote_test_support import local_mirror_removal_transport
from scripts.review_links import change_browser, change_page, new_item_dialog, reply_proofs, reply_tokens, review_actions, review_items, review_later, review_submissions
from scripts.herdr.missing_binary import MISSING_HERDR_BIN

SCRIPT = Path(__file__).with_name("tidy_wrapped.py")
PUBLISH_MIRROR = """import json, sys
from scripts.copies import copies, remote_copy_records
from scripts.copies.copies_test_support import publish_mirror
owner, repository, host, path, session = json.loads(sys.argv[1])
sys.exit(publish_mirror(remote_copy_records.RemoteMirror(owner, copies.SelectedRepository(repository), host, path, session)))
"""


@contextmanager
def process_paths(environment: Mapping[str, str]) -> Generator[None]:
    """Bind the import-time paths that a new tidy_wrapped.py process reads from `environment`."""
    home = Path(environment["HOME"])
    with mock.patch.dict(os.environ, environment):
        showrunner_state = state_root()
    run_root = Path(environment.get("SCRATCH_ROOT") or "/tmp/claude/scratch").parent / "unit"
    notifier = Path(environment.get("NOTIFIER_STATE_DIR") or home / ".local/state/notifier")
    with ExitStack() as scope:
        for module, name, value in (
            (tidy_wrapped, "STATE_DIR", Path(environment.get("SHOWRUNNER_STATE_DIR") or home / ".local/state/showrunner")),
            (tidy_wrapped, "NOTIFIER_STATE_DIR", notifier),
            (showrunners, "NOTIFIER_STATE_DIR", notifier),
            (showrunners, "SHOWRUNNER_STATE_DIR", showrunner_state),
            (unit_runs, "RUN_ROOT", run_root),
            (unit_runs, "FORMER_RUN_ROOT", run_root.parent / "delegate"),
            (unit_runs, "ASTRA_RUN_ROOT", Path(environment.get("ASTRA_REVIEW_DIR") or "/tmp/claude/astra")),
            (buildlog_record, "LEDGER", home / ".local/state/verify/events.jsonl"),
            (models_registry, "DEFAULT_PATH", home / ".claude/config/models.conf"),
            (notify_review, "STATE_DIR", home / ".local/state/notify"),
            (notify_review, "GUIDE", home / "rust/nate_style/message"),
            (notify_review, "LOADER", home / ".claude/scripts/ux_style/load-ux-style.sh"),
            (notify_review, "EXPIRY_KEYS_FILE", home / ".config/pushover/env"),
        ):
            _ = scope.enter_context(mock.patch.object(module, name, value))
        yield


def production(status: str) -> str:
    return f"# Example\n\n> **Status: PRODUCTION — {status}.** One line.\n"


class TidyWrappedTests(unittest.TestCase):
    root: Path = Path()
    state: Path = Path()
    notifier: Path = Path()

    @override
    def setUp(self) -> None:
        self.enterContext(accepting_console_text())
        _ = self.enterContext(fake_cargo_output_roots(children=True))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / "showrunner"
        self.notifier = self.root / "notifier"
        self.notifier.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {
            **copies_environment(self.root), "HERDR_BIN": MISSING_HERDR_BIN,
            "XDG_STATE_HOME": str(self.root / "key-state"),
        }))
        _ = self.enterContext(mock.patch.object(reply_tokens, "platform", "linux"))
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))

    def write(self, path: Path, content: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(content, encoding="utf-8")
        return path

    def doc(self, production_name: str, status: str) -> Path:
        document = self.write(self.root / "docs" / f"{production_name}-production.md", production(status))
        _ = self.owner(production_name)
        return document

    def owner(self, production_name: str) -> staff.StaffRow:
        document = self.root / "docs" / f"{production_name}-production.md"
        rows = [row for row in staff.initial_snapshot().rows
                if isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)) and row.doc.path == document]
        if rows:
            return rows[0]
        return fixture_member("showrunner", name=production_name, runtime_id=fixture_runtime_id("tidy:" + production_name),
                              doc=staff.WrappedDoc(remote.local_machine(), document))

    def state_files(self, production_name: str) -> tuple[Path, ...]:
        owner = self.owner(production_name)
        return tuple(self.write(path, "[]\n") for path in (
            self.state / "footers-off" / owner.id,
            self.state / "outstanding" / f"{owner.id}.json",
            self.state / owner.id / "log-backups" / "log-1.md"))

    def run_tidy(self, *docs: Path) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "SHOWRUNNER_STATE_DIR": str(self.state), "NOTIFIER_STATE_DIR": str(self.notifier)}
        arguments = [str(doc) for doc in docs]
        if process_boundary_for_case(self):
            return subprocess.run([sys.executable, str(SCRIPT), *arguments], env=env,
                                  capture_output=True, text=True, check=False,
                                  timeout=TEST_HANG_GUARD_SECS)
        with process_paths(env):
            return invoke_cli(tidy_wrapped, lambda: tidy_wrapped.main(arguments), arguments, env, Path.cwd())

    def review_wrap_fixture(self) -> tuple[Path, staff.StaffRow, staff.StaffRow]:
        checkout = self.root / "checkout"
        _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True, capture_output=True)
        _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "review_links.conf")
        environment = {**source_environment(self.root / "sources"), "SHOWRUNNER_STATE_DIR": str(self.state),
                       "REVIEW_LINKS_ROOT": str(self.root / "review")}
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment)))
        _ = self.enterContext(isolated_source_readers())
        fields = "\n- **Merge branch:** main\n"
        parent_doc = self.write(checkout / "parent.md", production("running") + fields)
        parent = fixture_member("showrunner", name="parent", doc=staff.LiveDoc(remote.local_machine(), parent_doc))
        child_doc = self.write(checkout / "child.md", production("running") + fields)
        child = fixture_member("showrunner", name="child", parent=parent.id,
                               doc=staff.LiveDoc(remote.local_machine(), child_doc))
        return child_doc, child, parent

    def user_request(self, kind: new_item_dialog.SubmissionKind, owner: staff.StaffId, number: int = 1
                     ) -> new_item_dialog.NewItemRequest:
        evidence = new_item_dialog.BuildStepEvidence(
            "2026-11-17T08:00:00+00:00", "step-1", "Run tests", "child", (),
            new_item_dialog.MemoryReading(1, 2, ()), "Test detail", "failed", ())
        return new_item_dialog.NewItemRequest(f"r1-{number:032x}-{kind}-{owner}", kind, owner,
                                              "Check this result.\n\nThe evidence has two lines.", evidence)

    def store_hash_only_proof(self, saved: review_submissions.SavedSubmission
                              ) -> tuple[reply_proofs.SubmissionIdentity, reply_proofs.NoteProof]:
        identity = reply_proofs.SubmissionIdentity(saved.id, saved.request_id)
        proof = review_submissions.current_reply_proof(saved.key)
        retained = reply_proofs.NoteProof(reply=reply_tokens.LegacyReplyProof(proof.sha256))
        with reply_proofs.publishing(identity, retained):
            pass
        return identity, retained

    def test_mac_wrap_sends_the_records_to_natedev_before_it_removes_state(self) -> None:
        doc = self.doc("done", "wrapped")
        own = self.state_files("done")
        owner = self.owner("done")
        unit = fixture_member("unit", name="done-unit", parent=owner.id)
        # Only this program runs as the Mac. The staff fixture stays on this machine.
        command = mock.Mock(side_effect=[1, 0])
        mac_staff = ModuleType("staff")
        vars(mac_staff).update(vars(staff), is_owner=lambda: False, record_command=command)
        with mock.patch.object(tidy_wrapped, "staff", mac_staff):
            refused = self.run_tidy(doc)
            self.assertEqual(refused.returncode, 1)
            self.assertIn("natedev did not close the records", refused.stderr)
            # The log copy is already in the permanent backup. The other state stays for the next run.
            self.assertTrue(all(path.exists() for path in own[:2]))
            result = self.run_tidy(doc)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertFalse(any(path.exists() for path in own))
        self.assertEqual([found.args[1] for found in command.call_args_list], [["--owner", owner.id, unit.id]] * 2)

    def test_natedev_closes_a_wrapped_production_without_its_document(self) -> None:
        doc, child, parent = self.review_wrap_fixture()
        saved = review_submissions.submit(self.user_request(new_item_dialog.SubmissionKind.BUG, child.id))
        doc.unlink()
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(tidy_wrapped.main(["--owner", child.id]), 1)
        self.assertIn("not wrapped", errors.getvalue())
        self.assertTrue(saved.path.exists())
        wrapped = replace(child, doc=staff.WrappedDoc("mac", doc))
        members = staff.StaffSnapshot(tuple(wrapped if row.id == child.id else row for row in staff.snapshot().rows))
        with mock.patch.object(staff, "snapshot", return_value=members):
            self.assertEqual(tidy_wrapped.main(["--owner", child.id]), 0)
        self.assertEqual([item.id for item in investigation.records(parent.id)], [saved.id])
        self.assertFalse(saved.path.exists())

    def test_wrap_moves_open_user_reports_and_their_receipts(self) -> None:
        doc, child, parent = self.review_wrap_fixture()
        requests = [self.user_request(kind, child.id) for kind in
                    (new_item_dialog.SubmissionKind.BUG, new_item_dialog.SubmissionKind.INVESTIGATION)]
        saved = [review_submissions.submit(request) for request in requests]
        deadline = datetime.now(timezone.utc) + timedelta(days=1)
        for item in saved:
            review_later.save(f"investigation/{child.id}/{item.id}", deadline)
        self.assertTrue(review_submissions.answer(saved[1].key, "Ready for the user", saved[1].owner))
        previous = [investigation.read_review_record(item.path) for item in saved]
        closed = review_submissions.submit(self.user_request(new_item_dialog.SubmissionKind.BUG, child.id, 2))
        self.assertTrue(review_submissions.answer(closed.key, "Fixed", closed.owner))
        _ = investigation.mark_read(child.id, closed.id)
        native = investigation.write_record(child.id, "Native report", "Keep the unit filing in its native store.",
                                    waiting_why="Check the report")
        originals = {item.key: item.path.read_bytes() for item in saved}

        _ = self.write(doc, doc.read_text().replace("— running.**", "— wrapped.**"))
        result = self.run_tidy(doc)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(investigation.records(parent.id), [replace(item, owner=parent.id) for item in previous])
        self.assertEqual([item.id for item in investigation.records(child.id, include_read=True)], [closed.id, native.id])
        for request, original in zip(requests, saved, strict=True):
            with self.subTest(kind=request.kind):
                retry = review_submissions.submit(request)
                self.assertEqual((retry.key, retry.owner, retry.original_path), (original.key, parent.id, original.path))
                self.assertEqual(retry.path.parent, investigation.folder(parent.id))
                self.assertEqual(retry.path.read_bytes(), originals[original.key].replace(
                    f'owner: "{child.id}"\n'.encode(), f'owner: "{parent.id}"\n'.encode(), 1))
                token = original.reply_token if request.kind == new_item_dialog.SubmissionKind.BUG else ""
                self.assertEqual(retry.reply_token, token)
                report = investigation.read_review_record(retry.path)
                self.assertEqual(report.source_owner, child.id)
                item = review_items.investigation_item(report, staff.snapshot(), retry.path)
                self.assertEqual(item.owner, parent.id)
                self.assertNotIn(f"investigation/{child.id}/{original.id}", review_later.times())
                self.assertEqual(review_items.with_later([item])[0].times.later, deadline)
                self.assertFalse(original.path.exists())
                receipt = review_submissions.image_folder(retry).parent / "receipt.json"
                self.assertEqual(json.loads(receipt.read_text())["path"], str(retry.path))
        self.assertEqual(self.run_tidy(doc).returncode, 0)
        self.assertEqual(len(investigation.records(parent.id)), len(saved))

    def test_wrapped_delivery_claim_uses_the_native_owner_and_survives_a_missing_receipt(self) -> None:
        doc, child, parent = self.review_wrap_fixture()
        request = self.user_request(new_item_dialog.SubmissionKind.BUG, child.id)
        original = review_submissions.submit(request)
        _ = self.write(doc, doc.read_text().replace("— running.**", "— wrapped.**"))
        result = self.run_tidy(doc)
        self.assertEqual(result.returncode, 0, result.stderr)
        root = self.root / "review"
        status = change_page.DeliveryStatus(root)
        with mock.patch.object(change_page, "send_to_staff") as send:
            delivery = review_actions.prepare_submission_delivery(original, request.words, status)
            assert isinstance(delivery, change_page.MessageDelivery)
            self.assertEqual(delivery.recipients, (parent.id,))
            change_page.deliver(delivery, status)
            (review_submissions.image_folder(original).parent / "receipt.json").unlink()
            restarted = change_page.DeliveryStatus(root)
            replay = review_submissions.submit(request)
            self.assertEqual((replay.owner, replay.original_path), (parent.id, original.path))
            change_page.deliver(review_actions.prepare_submission_delivery(replay, request.words, restarted), restarted)
            send.assert_called_once()
        self.assertEqual(len(investigation.records(parent.id, include_read=True)), 1)
        self.assertEqual(investigation.records(child.id, include_read=True), [])

    def test_restart_finishes_a_wrap_that_published_both_copies(self) -> None:
        self.check_wrap_recovery("destination reply")

    def test_restart_keeps_the_reply_saved_through_the_old_receipt(self) -> None:
        self.check_wrap_recovery("source reply")

    def test_restart_keeps_a_destination_mark_read_before_the_receipt_moves(self) -> None:
        self.check_wrap_recovery("destination read")

    def test_restart_keeps_the_destination_reply_when_the_receipt_is_missing(self) -> None:
        self.check_wrap_recovery("destination reply", remove_receipt=True)

    def test_restart_preserves_the_changed_destination_with_hash_only_proof(self) -> None:
        self.check_wrap_recovery("destination reply", hash_only_proof=True)

    def test_restart_replaces_a_legacy_token_in_the_changed_destination(self) -> None:
        self.check_wrap_recovery("destination reply", legacy_target=True)

    def test_restart_refuses_to_remove_either_copy_when_both_change(self) -> None:
        self.check_wrap_recovery("both replies")

    def test_restart_refuses_to_remove_either_copy_when_a_digest_is_missing(self) -> None:
        self.check_wrap_recovery("missing digest")

    def check_wrap_recovery(
        self, change: Literal["source reply", "destination read", "destination reply", "both replies", "missing digest"],
        *, remove_receipt: bool = False, hash_only_proof: bool = False, legacy_target: bool = False,
    ) -> None:
        class StoppedWrap(BaseException):
            """The process stops without rolling back the move."""

        doc, child, parent = self.review_wrap_fixture()
        request = self.user_request(new_item_dialog.SubmissionKind.BUG, child.id)
        original = review_submissions.submit(request)
        target = investigation.folder(parent.id) / original.path.name
        receipt = review_submissions.image_folder(original).parent / "receipt.json"
        journal = receipt.with_name("move.json")
        stop_before_receipt = change != "destination reply"
        _ = self.write(doc, doc.read_text().replace("— running.**", "— wrapped.**"))
        root = self.root / "review"
        status = change_page.DeliveryStatus(root)
        unlink = Path.unlink
        write_text = atomic_file.write_text_atomic

        def stop_at_source(path: Path, missing_ok: bool = False) -> None:
            if path == original.path:
                raise StoppedWrap
            unlink(path, missing_ok)

        def stop_at_receipt(path: Path, text: str, *, new_file_mode: int | None = None) -> None:
            if stop_before_receipt and path == receipt:
                raise StoppedWrap
            write_text(path, text, new_file_mode=new_file_mode)

        with mock.patch.object(change_page, "send_to_staff") as send:
            change_page.deliver(review_actions.prepare_submission_delivery(original, request.words, status), status)
            if change == "destination read":
                # The answer follows the delivery that carried its reply token.
                self.assertTrue(review_submissions.answer(original.key, "Reply before wrap", original.owner))
            with (mock.patch.object(tidy_wrapped, "STATE_DIR", self.state),
                  mock.patch.object(Path, "unlink", autospec=True, side_effect=stop_at_source),
                  mock.patch.object(atomic_file, "write_text_atomic", side_effect=stop_at_receipt),
                  self.assertRaises(StoppedWrap)):
                _ = tidy_wrapped.tidy(child.name, doc)
            self.assertTrue(original.path.exists())
            self.assertTrue(target.exists())
            current = original.path if stop_before_receipt else target
            self.assertEqual(json.loads(receipt.read_text())["path"], str(current))
            move_fields = cast(dict[str, str], json.loads(journal.read_text()))
            self.assertEqual(move_fields["source_digest"], sha256(original.path.read_bytes()).hexdigest())
            self.assertEqual(move_fields["destination_digest"], sha256(target.read_bytes()).hexdigest())

            if change in ("source reply", "both replies"):
                self.assertTrue(review_submissions.answer(original.key, "Source reply", original.owner))
            if change == "destination reply":
                self.assertTrue(review_submissions.answer(original.key, "Destination reply", original.owner))
            if change == "both replies":
                key = new_item_dialog.read_submission_key(original.key)
                self.assertTrue(investigation.answer_submission(
                    target, key, "Destination reply", original.owner, owner=parent.id))
            if change == "destination read":
                self.assertEqual(investigation.mark_read(parent.id, original.id).state, investigation.InvestigationState.READ)
            if change == "missing digest":
                del move_fields["destination_digest"]
                _ = journal.write_text(json.dumps(move_fields))
            expected_target = target.read_bytes()
            if legacy_target:
                identity = original.details.proof_identity(original.id)
                token = reply_tokens.RawReplyToken(original.reply_token)
                expected_proof = reply_proofs.NoteProof(reply=reply_tokens.LegacyReplyProof(reply_tokens.digest(token)))
                lines = expected_target.decode().splitlines(keepends=True)
                for index, line in enumerate(lines):
                    if line.startswith("review_submission: "):
                        submission = cast(str, json.loads(line.removeprefix("review_submission: ")))
                        fields = cast(dict[str, object], json.loads(submission))
                        fields["reply_token"] = token
                        lines[index] = "review_submission: " + json.dumps(json.dumps(fields, ensure_ascii=False)) + "\n"
                        break
                else:
                    self.fail("The destination has no Review submission.")
                reply_proofs.path_for(identity).unlink()
                _ = target.write_text("".join(lines))
            elif hash_only_proof:
                identity, expected_proof = self.store_hash_only_proof(original)
            else:
                identity = reply_proofs.SubmissionIdentity(original.id, original.request_id)
                expected_proof = reply_proofs.read(identity)
            if remove_receipt:
                receipt.unlink()
            preserved_paths = (original.path, target, journal)
            before = tuple(path.read_bytes() for path in preserved_paths)
            restarted = change_page.DeliveryStatus(root)
            with redirect_stderr(io.StringIO()) as errors:
                tidy_wrapped.recover_review_moves(root)
            change_page.recover_pending(restarted)
            if change in ("both replies", "missing digest"):
                reason = "both copies changed" if change == "both replies" else "missing content digests"
                self.assertIn(reason, errors.getvalue())
                self.assertEqual(tuple(path.read_bytes() for path in preserved_paths), before)
                send.assert_called_once()
                return
            self.assertEqual(errors.getvalue(), "")
            replay = review_submissions.submit(request)
            change_page.deliver(review_actions.prepare_submission_delivery(replay, request.words, restarted), restarted)
            send.assert_called_once()
        self.assertTrue(reply_proofs.read(identity) == expected_proof)
        self.assertFalse(original.path.exists())
        self.assertFalse(journal.exists())
        self.assertEqual([item.id for item in investigation.records(parent.id, include_read=True)], [original.id])
        kept = investigation.read_review_record(target)
        if change == "source reply":
            self.assertEqual(kept.answer, "Source reply")
        else:
            self.assertEqual(target.read_bytes(), expected_target)
            if change == "destination read":
                self.assertEqual(kept.state, investigation.InvestigationState.READ)
            else:
                self.assertEqual(kept.answer, "Destination reply")

    def test_wrap_allocates_a_private_question_once(self) -> None:
        from scripts.production import the_list
        from scripts.production.staff_test_support import fixture_list_producer

        _, child, parent = self.review_wrap_fixture()
        saved = review_submissions.submit(self.user_request(new_item_dialog.SubmissionKind.QUESTION, child.id))
        self.assertEqual(saved.path.parent.name, "unallocated-list")
        tidy_wrapped.transfer_list_questions(child.id, parent.id)
        record = update_registration.read_review_question(saved.path)
        self.assertEqual(record.owner, parent.id)
        _ = fixture_list_producer()
        members = staff.snapshot()
        the_list.allocate_saved_question(record, members)
        public, = update_registration.list_question_paths(parent.id)
        self.assertEqual(update_registration.read_review_question(public).owner, parent.id)
        self.assertTrue(public.stem.startswith("L"))
        the_list.allocate_saved_question(record, members)
        self.assertEqual(list(update_registration.list_question_paths(parent.id)), [public])

    def test_a_question_with_no_list_producer_has_its_full_key_command(self) -> None:
        _, child, _ = self.review_wrap_fixture()
        saved = review_submissions.submit(self.user_request(new_item_dialog.SubmissionKind.QUESTION, child.id))
        self.assertEqual(saved.path.parent.name, "unallocated-list")
        self.assertIsNone(review_submissions.list_reply(saved.key))
        self.assertEqual(change_page.scoped_reply_message(saved.key).text, change_page.reply_command(saved.key))
        self.assertTrue(review_submissions.answer(saved.key, "The step failed.", saved.owner))

    def test_reply_before_wrap_retry_removes_the_staged_link(self) -> None:
        from scripts.production import list_records

        _, child, parent = self.review_wrap_fixture()
        saved = review_submissions.submit(self.user_request(new_item_dialog.SubmissionKind.QUESTION, child.id))
        with (mock.patch.object(list_records.UnallocatedQuestions, "write", side_effect=InterruptedError),
              self.assertRaises(InterruptedError)):
            tidy_wrapped.transfer_list_questions(child.id, parent.id)
        self.assertIn(saved.path, update_registration.list_question_paths(parent.id))
        self.assertTrue(review_submissions.answer(saved.key, "Reply before retry", saved.owner))
        tidy_wrapped.transfer_list_questions(child.id, parent.id)
        self.assertNotIn(saved.path, update_registration.list_question_paths(parent.id))
        self.assertIn(saved.path, update_registration.list_question_paths(child.id))

    def test_wrap_preserves_a_pending_scoped_question_reply(self) -> None:
        doc, child, parent = self.review_wrap_fixture()
        request = self.user_request(new_item_dialog.SubmissionKind.QUESTION, child.id)
        from scripts.for_you.action import ActionListItem
        from scripts.production import list_records, the_list
        from scripts.production.staff_test_support import fixture_list_producer
        from scripts.review_links import for_you

        with legacy_question_store():
            sent = review_submissions.submit(request)
        token = sent.reply_token
        identity, expected_proof = self.store_hash_only_proof(sent)
        original = sent.path.read_bytes()
        self.assertFalse(any(name.encode() in original for name in reply_proofs.SUBMISSION_FIELDS))
        expected = original.replace(f"production_id: {child.id}\n".encode(), f"production_id: {parent.id}\n".encode(), 1)
        _ = fixture_list_producer()
        numbered, native = [review_submissions.submit(self.user_request(new_item_dialog.SubmissionKind.QUESTION, child.id, n)) for n in (2, 3)]
        _ = self.store_hash_only_proof(numbered)
        # Reproduce a List registration with no separate Q number.
        record = update_registration.read_review_question(native.path)
        old_link = update_registration.question_link(record)
        proof = reply_proofs.read(native.details.proof_identity(native.id))
        del record.item["review_id"]
        with reply_proofs.publishing(native.details.proof_identity(native.path.stem), proof):
            the_list.save_question_registration(record)
            _ = old_link.rename(update_registration.question_link(record))
        reply_tokens.path().unlink()

        def cards(number: int) -> tuple[str, ...]:
            page = for_you.read(members=staff.local_snapshot())
            return tuple(row.tab for row in page.open_rows if row.item == ActionListItem(number))

        before = [update_registration.read_review_question(saved.path) for saved in (numbered, native)]
        items = [list_records.load_question_item(row.path) for row in before]
        tabs = [cards(item.number) for item in items]
        proofs = [update_registration.review_submission(row).reply_proof for row in before]

        _ = self.write(doc, doc.read_text().replace("— running.**", "— wrapped.**"))
        with (mock.patch.object(the_list, "publish_list_replacements", side_effect=InterruptedError),
              self.assertRaises(InterruptedError)):
            tidy_wrapped.keep_open_review_items(child, (), doc, update_registration.QuestionStaff.read())
        visible = [row.path for owner in (child, parent)
                   for row in update_registration.question_records_for_owner(owner.id, strict=True)]
        for row in before:
            self.assertEqual(visible.count(row.path), 1)
        result = self.run_tidy(doc)
        self.assertEqual(result.returncode, 0, result.stderr)
        for row, item, expected_tabs, expected_reply in zip(before, items, tabs, proofs, strict=True):
            with self.subTest(identity=row.item.get("review_id")):
                current = update_registration.read_review_question(row.path)
                self.assertEqual(current, replace(row, owner=parent.id))
                self.assertEqual(update_registration.review_submission(current).reply_proof, expected_reply)
                self.assertNotIn(row.path, update_registration.list_question_paths(child.id))
                self.assertIn(row.path, update_registration.list_question_paths(parent.id))
                after = list_records.load_question_item(row.path)
                self.assertEqual(after, replace(item, question_registration=after.question_registration))
                self.assertEqual(cards(item.number), expected_tabs)
        self.assertTrue(review_submissions.answer(numbered.key, "The List reply", numbered.owner))
        moved = review_submissions.submit(request)
        self.assertEqual((moved.key, moved.owner, moved.original_path), (sent.key, parent.id, sent.path))
        self.assertFalse(sent.path.exists())
        self.assertEqual(moved.path.read_bytes(), expected)
        self.assertTrue(reply_proofs.read(identity) == expected_proof)
        self.assertFalse(reply_tokens.path().exists())
        self.assertTrue(new_item_dialog.matches_reply_token(moved.details, token))
        self.assertTrue(review_submissions.answer(sent.key, "Reply after wrap", sent.owner))
        self.assertFalse(review_submissions.answer(sent.key, "Reply after wrap", sent.owner))
        replied = update_registration.read_review_question(moved.path)
        self.assertEqual(replied.item.get("followups"), [{"followup": request.words, "reply": "Reply after wrap"}])
        self.assertNotIn("followup", replied.item)
        self.assertFalse(reply_tokens.path().exists())

    @legacy_question_store()
    def test_wrap_moves_a_legacy_question_proof(self) -> None:
        doc, child, parent = self.review_wrap_fixture()
        request = self.user_request(new_item_dialog.SubmissionKind.QUESTION, child.id)
        sent = review_submissions.submit(request)
        token = sent.reply_token
        identity = sent.details.proof_identity(sent.id)
        reply_proofs.path_for(identity).unlink()
        clean = sent.path.read_bytes()
        marker = b'"images": []'
        legacy = (', ' + json.dumps({"reply_token": token})[1:-1]).encode()
        self.assertTrue(marker in clean)
        original = clean.replace(marker, marker + legacy, 1)
        _ = sent.path.write_bytes(original)

        _ = self.write(doc, doc.read_text().replace("— running.**", "— wrapped.**"))
        result = self.run_tidy(doc)
        self.assertEqual(result.returncode, 0)
        self.assertFalse(sent.path.exists())
        backups = self.state / "review-reply-proof-backups"
        backup, = (path for path in backups.iterdir() if path.is_dir())
        copy = backup / sent.path.relative_to(sent.path.anchor)
        self.assertTrue(copy.read_bytes() == original)
        report = reply_proofs.move_journal_path()
        self.assertEqual(json.loads(report.read_text()), {"path": str(sent.path), "fields": ["reply_token"]})
        expected_proof = reply_tokens.LegacyReplyProof(reply_tokens.digest(reply_tokens.RawReplyToken(token)))
        self.assertTrue(reply_proofs.read(identity).reply == expected_proof)
        moved = review_submissions.submit(request)
        expected = clean.replace(f"production_id: {child.id}\n".encode(), f"production_id: {parent.id}\n".encode(), 1)
        self.assertTrue(moved.path.read_bytes() == expected)
        self.assertTrue(review_submissions.answer(sent.key, "Reply after wrap", sent.owner))

    def test_wrap_refuses_an_id_collision_without_moving_either_record(self) -> None:
        doc, child, parent = self.review_wrap_fixture()
        request = self.user_request(new_item_dialog.SubmissionKind.BUG, child.id)
        sent = review_submissions.submit(request)
        other = investigation.write_record(parent.id, "Parent report", "Keep the parent report.", waiting_why="Check it")
        other_path = investigation.folder(parent.id) / f"{other.id}.md"
        occupied = self.write(other_path.with_name(f"{sent.id}.md"),
                              other_path.read_text().replace(f'id: "{other.id}"', f'id: "{sent.id}"', 1))
        other_path.unlink()
        before = (sent.path.read_bytes(), occupied.read_bytes())

        _ = self.write(doc, doc.read_text().replace("— running.**", "— wrapped.**"))
        result = self.run_tidy(doc)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(f"{sent.id}: ID collision in {parent.id}'s store", result.stderr)
        self.assertEqual((sent.path.read_bytes(), occupied.read_bytes()), before)
        self.assertEqual(review_submissions.submit(request).path, sent.path)

    def test_wrap_retries_after_source_removal_fails(self) -> None:
        doc, child, parent = self.review_wrap_fixture()
        request = self.user_request(new_item_dialog.SubmissionKind.BUG, child.id)
        sent = review_submissions.submit(request)
        receipt = review_submissions.image_folder(sent).parent / "receipt.json"
        before = (sent.path.read_bytes(), receipt.read_bytes())
        _ = self.write(doc, doc.read_text().replace("— running.**", "— wrapped.**"))
        unlink = Path.unlink

        def refuse_source(path: Path, missing_ok: bool = False) -> None:
            if path == sent.path:
                raise PermissionError("Cannot remove the source record")
            unlink(path, missing_ok)

        with (mock.patch.object(tidy_wrapped, "STATE_DIR", self.state),
              mock.patch.object(Path, "unlink", autospec=True, side_effect=refuse_source),
              self.assertRaisesRegex(PermissionError, "Cannot remove the source record")):
            _ = tidy_wrapped.tidy(child.name, doc)

        self.assertEqual((sent.path.read_bytes(), receipt.read_bytes()), before)
        self.assertEqual(investigation.records(parent.id), [])
        self.assertEqual(self.run_tidy(doc).returncode, 0)
        self.assertEqual(review_submissions.submit(request).owner, parent.id)

    def test_returned_question_uses_its_scoped_key_among_matching_titles(self) -> None:
        from scripts.review_links.test_change_page import BrowserForms

        doc, child, _ = self.review_wrap_fixture()
        kind = new_item_dialog.SubmissionKind.QUESTION
        first = review_submissions.submit(self.user_request(kind, child.id))
        second = review_submissions.submit(self.user_request(kind, child.id, 2))
        self.assertTrue(review_submissions.answer(first.key, "First reply", first.owner))
        self.assertTrue(review_submissions.answer(second.key, "Second reply", second.owner))
        record = update_registration.read_review_question(second.path)
        key = change_browser.question_key(record)
        self.assertEqual(key, second.key)
        question = change_browser.WaitingQuestion(key, child.name, record, doc, child.id, child.name)
        status = change_page.DeliveryStatus(self.root / "review")
        browser = change_page.ReviewBrowser("fixture", kind="questions")
        prepared = change_browser.PreparedReviews((), {}, {}, (question,), (child.name,), staff.snapshot())
        with mock.patch.object(change_browser, "prepare", return_value=prepared):
            forms = BrowserForms()
            forms.feed(change_browser.render(browser, status).decode())
            fields = forms.rows[key] | {"outcome": "followup", "feedback": "More detail?"}
            delivery, _ = change_browser.submit(browser, urlencode(fields), status)
        assert isinstance(delivery, change_page.MessageDelivery)

        self.assertNotIn("followup", update_registration.read_review_question(first.path).item)
        current = update_registration.read_review_question(second.path)
        self.assertEqual(current.item.get("followup", {}).get("text"), "More detail?")
        # The saved message has the full key. The sent message also names the new wait.
        self.assertIn(change_page.reply_command(second.key), delivery.message)
        self.assertIn(change_page.reply_command(second.key, "Q2-2"), change_page.outbound_review_message(delivery).text)
        for earlier in (second.reply_token, ""):
            with self.assertRaisesRegex(list_records.ListError, "Q2 no longer waits for an answer. nate asked a follow-up."):
                _ = the_list.answer_sent_item(second.key, "Old words", child, staff.snapshot(), earlier)
        self.assertTrue(review_submissions.answer(second.key, "More detail", second.owner))






    @process_boundary
    def test_wrap_removes_production_and_unit_checkouts_before_state(self) -> None:
        source = ImmutableGitSeed.create(self.root, "main", "Cleanup Test",
                                          "cleanup@example.invalid", {"Cargo.toml": "[workspace]\n", "file.txt": "content"}).checkout
        doc = self.doc("done", "wrapped")
        owner = self.owner("done")
        alpha = fixture_member("unit", name="alpha", parent=owner.id)
        beta = fixture_member("unit", name="beta", parent=owner.id,
                           worktree=staff.RemovedWorktree(remote.local_machine(), self.root / "beta"))
        state = self.state_files("done")
        with copies.standing(str(alpha.id), source, copies.CommittedSource("HEAD")) as unit_tree:
            unit_tree_cache = (unit_tree / "target").resolve().parent
            with copies.standing(str(owner.id), source, copies.CommittedSource("HEAD")) as production_tree:
                production_tree_cache = (production_tree / "target").resolve().parent
            with copies.standing(str(beta.id), source, copies.CommittedSource("HEAD")) as retired_tree:
                retired_tree_cache = (retired_tree / "target").resolve().parent
            with copies.standing("live", source, copies.CommittedSource("HEAD")) as unrelated:
                unrelated_cache = (unrelated / "target").resolve().parent
            during_use = self.run_tidy(doc)
            self.assertEqual(during_use.returncode, 0, during_use.stdout + during_use.stderr)
            self.assertFalse(any(path.exists() for path in state))
            self.assertEqual(build_folders.build_folder_state(unit_tree), "held")
        result = self.run_tidy(doc)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for tree in (unit_tree, production_tree, retired_tree, unit_tree_cache, production_tree_cache, retired_tree_cache):
            self.assertTrue(tree.exists())
            self.assertEqual(build_folders.build_folder_state(tree), "free")
        self.assertTrue(unrelated.exists())
        self.assertEqual(build_folders.build_folder_state(unrelated), "free")
        self.assertTrue(unrelated_cache.is_dir())
        self.assertFalse(any(path.exists() for path in state))
        self.assertEqual(self.run_tidy(doc).returncode, 0)

    def test_wrap_removes_unit_row_copies_and_keeps_another_units_copy(self) -> None:
        source = ImmutableGitSeed.create(self.root, "main", "Cleanup Test",
                                         "cleanup@example.invalid", {"Cargo.toml": "[workspace]\n", "file.txt": "content"}).checkout
        doc = self.doc("done", "wrapped")
        owner = self.owner("done")
        active = fixture_member("unit", name="alpha", parent=owner.id)
        retired = fixture_member("unit", name="beta", parent=owner.id,
                                 worktree=staff.RemovedWorktree(remote.local_machine(), self.root / "beta"))
        other = fixture_member("unit", name="live", parent=self.owner("live").id)
        with copies.standing(str(active.id), source, copies.CommittedSource("HEAD")) as unit_tree:
            unit_tree_cache = (unit_tree / "target").resolve().parent
        with copies.standing(str(retired.id), source, copies.CommittedSource("HEAD")) as retired_tree:
            retired_tree_cache = (retired_tree / "target").resolve().parent
        with copies.standing(str(other.id), source, copies.CommittedSource("HEAD")) as unrelated:
            unrelated_cache = (unrelated / "target").resolve().parent
        result = self.run_tidy(doc)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(unit_tree.exists())
        self.assertEqual(build_folders.build_folder_state(unit_tree), "free")
        self.assertTrue(retired_tree.exists())
        self.assertEqual(build_folders.build_folder_state(retired_tree), "free")
        self.assertTrue(unrelated.exists())
        self.assertEqual(build_folders.build_folder_state(unrelated), "free")
        self.assertTrue(unrelated_cache.is_dir())
        self.assertTrue(unit_tree_cache.exists())
        self.assertEqual(build_folders.build_folder_state(unit_tree_cache), "free")
        self.assertTrue(retired_tree_cache.exists())
        self.assertEqual(build_folders.build_folder_state(retired_tree_cache), "free")

    def test_wrap_keeps_state_until_a_damaged_copy_record_is_repaired(self) -> None:
        source = ImmutableGitSeed.create(self.root, "main", "Cleanup Test",
                                          "cleanup@example.invalid", {"Cargo.toml": "[workspace]\n", "file.txt": "content"}).checkout
        doc = self.doc("done", "wrapped")
        state = self.state_files("done")
        owner = self.owner("done").id
        legacy_log = state[-1].read_bytes()
        backup = production_backup_root() / owner / "log-backups" / "log-1.md"
        with registered_workspace(str(owner), source, "HEAD", name="damaged", branch="worker") as tree:
            pass
        record = tree / copy_record.RECORD
        original = record.read_text()
        _ = record.write_text("{invalid")
        refused = self.run_tidy(doc)
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn(str(record), refused.stderr)
        self.assertTrue(all(path.exists() for path in state[:-1]))
        self.assertEqual(backup.read_bytes(), legacy_log)
        _ = record.write_text(original)
        self.assertEqual(self.run_tidy(doc).returncode, 0)
        self.assertFalse(tree.exists())
        self.assertFalse(any(path.exists() for path in state))
        self.assertEqual(backup.read_bytes(), legacy_log)

    def test_wrap_accepts_production_and_unit_names_that_cannot_own_copies(self) -> None:
        doc = self.doc("Done_Name", "wrapped")
        owner = fixture_member("showrunner", name="Done_Name", doc=staff.WrappedDoc(remote.local_machine(), doc))
        _ = fixture_member("unit", name="Alpha_unit", parent=owner.id)
        state = self.state_files("Done_Name")
        result = self.run_tidy(doc)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(any(path.exists() for path in state))

    def test_a_wrapped_production_loses_its_own_files_and_keeps_the_others(self) -> None:
        own = self.state_files("done")
        other = self.state_files("live")
        result = self.run_tidy(self.doc("done", "wrapped"))
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(result.stdout, "done: removed 3 state files\n")
        self.assertFalse(any(path.exists() for path in own))
        self.assertFalse((self.state / self.owner("done").id).exists())
        self.assertTrue(all(path.exists() for path in other))

    def test_multiple_documents_share_one_question_staff_context(self) -> None:
        from scripts.production import tidy_wrapped
        from scripts.production.update_registration import QuestionStaff

        documents = [self.doc(production_name, "wrapped") for production_name in ("first", "second")]
        paths = [path for production_name in ("first", "second") for path in self.state_files(production_name)]
        environment = {**source_environment(self.root / "sources"),
                       "SHOWRUNNER_STATE_DIR": str(self.state), "NOTIFIER_STATE_DIR": str(self.notifier)}
        with (mock.patch.dict(os.environ, environment), isolated_source_readers(),
              mock.patch.object(tidy_wrapped, "STATE_DIR", self.state),
              mock.patch.object(tidy_wrapped, "NOTIFIER_STATE_DIR", self.notifier)):
            identities = QuestionStaff.read()
            with (mock.patch.object(QuestionStaff, "read", return_value=identities) as read_context,
                  mock.patch.object(tidy_wrapped, "owned_paths", wraps=tidy_wrapped.owned_paths) as owned,
                  mock.patch.object(copies, "remove_trees"), redirect_stdout(io.StringIO())):
                self.assertEqual(tidy_wrapped.main([str(document) for document in documents]), 0)
            read_context.assert_called_once_with()
            self.assertEqual(owned.call_count, 2)
            for call in owned.call_args_list:
                owner = cast(staff.StaffRow, call.args[0])
                self.assertIs(owner, identities.record.by_id(owner.id))
        self.assertFalse(any(path.exists() for path in paths))

    def test_f059_wrap_retains_a_question_in_the_former_default_folder(self) -> None:
        doc = self.doc("done", "wrapped")
        owner = self.owner("done")
        _ = doc.write_text(doc.read_text() + f"\n- **Proposals:** {self.root / 'external'}\n")
        fields = {"since": "2026-11-17T08:00", "text": "Retain this Question", "question": "Which way?",
                  "asked_by": str(owner.id), "review_id": "Q1"}
        path = self.write(self.state / owner.id / "questions/question-layout.md",
                          f"---\nrecord_type: question\nstatus: closed\nproduction_id: {owner.id}\n"
                          + f"asked_by: {owner.id}\nregistration: {json.dumps(fields)}\n---\nAnswer.\n")
        before = path.read_bytes()
        temporary = self.write(self.state / owner.id / "log-backups/old.md", "Remove this backup.\n")
        result = self.run_tidy(doc)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(path.exists())
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(temporary.exists())

    def test_wrap_closes_and_retains_questions_without_a_proposals_line(self) -> None:
        from scripts.production import tidy_wrapped

        doc = self.doc("done", "wrapped")
        owner = staff.rename(self.owner("done").id, "renamed-owner")
        _ = self.doc("live", "running")
        other = staff.rename(self.owner("live").id, "other")
        records: list[Path] = []
        for member, title in ((owner, "Choose the layout"), (other, "Choose the release")):
            fields = {"since": "2000-01-01T08:00", "text": title,
                      "question": title + "?", "asked_by": str(member.id)}
            records.append(self.write(self.state / member.id / "questions/question-layout.md",
                "---\nrecord_type: question\nstatus: open\n"
                + f"production_id: {member.id}\nasked_by: {member.id}\n"
                + f"registration: {json.dumps(fields)}\n---\n# {title}\n"))
        own, unrelated = records
        unrelated_before = unrelated.read_bytes(), unrelated.stat().st_mtime_ns
        reminders = self.write(self.state / "outstanding" / f"{owner.id}.json", "[]\n")
        environment = {**os.environ, **source_environment(self.root / "sources"),
                       "HOME": str(self.root), "HERDR_BIN": MISSING_HERDR_BIN, "SHOWRUNNER_STATE_DIR": str(self.state),
                       "NOTIFIER_STATE_DIR": str(self.notifier)}
        with (mock.patch.dict(os.environ, environment), isolated_source_readers(),
              mock.patch.object(tidy_wrapped, "STATE_DIR", self.state),
              mock.patch.object(tidy_wrapped, "NOTIFIER_STATE_DIR", self.notifier)):
            result = invoke_cli(tidy_wrapped, lambda: tidy_wrapped.main([str(doc)]),
                                [str(doc)], environment, self.root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("status: closed", own.read_text().splitlines())
        self.assertIn(f"asked_by: {owner.id}", own.read_text().splitlines())
        self.assertEqual((unrelated.read_bytes(), unrelated.stat().st_mtime_ns), unrelated_before)
        self.assertFalse(reminders.exists())

    def test_wrap_refuses_ambiguous_document_ownership_without_changing_any_file(self) -> None:
        from scripts.production import tidy_wrapped

        checkout = self.root / "main"
        checkout.mkdir()

        def git(*arguments: str) -> None:
            result = subprocess.run(["git", *arguments], cwd=checkout, capture_output=True,
                                    text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(result.returncode, 0, result.stderr)

        git("init", "-b", "main")
        git("config", "user.name", "Cleanup Test")
        git("config", "user.email", "cleanup@example.invalid")
        folder = self.root / "questions"
        relative = Path("docs/plans/done-production.md")
        document = self.write(checkout / relative, production("wrapped") + f"\n- **Proposals:** `{folder}`\n")
        git("add", ".")
        git("commit", "-m", "Add a wrapped production")
        other = self.root / "other-owner"
        caller = self.root / "caller"
        git("worktree", "add", "-b", "other-owner", str(other))
        git("worktree", "add", "-b", "caller", str(caller))
        first = fixture_member("showrunner", name="first-owner", doc=staff.WrappedDoc(remote.local_machine(), document))
        second = fixture_member("showrunner", name="second-owner", doc=staff.WrappedDoc(remote.local_machine(), other / relative))
        fields = {"since": "2000-01-01T08:00", "text": "Choose the layout",
                  "question": "Keep this layout?", "asked_by": str(first.id)}
        question = self.write(folder / "question-layout.md",
                              "---\nrecord_type: question\nstatus: open\n"
                              + f"production_id: {first.id}\nasked_by: {first.id}\n"
                              + f"registration: {json.dumps(fields)}\n---\n# Choose the layout\n")
        state = self.state_files("done")
        paths = [*state, question, document, other / relative, caller / relative, self.root / "staff.json"]
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
        environment = {**os.environ, **source_environment(self.root / "sources"),
                       "HOME": str(self.root), "HERDR_BIN": MISSING_HERDR_BIN, "SHOWRUNNER_STATE_DIR": str(self.state),
                       "NOTIFIER_STATE_DIR": str(self.notifier)}
        with (mock.patch.dict(os.environ, environment), isolated_source_readers(),
              mock.patch.object(tidy_wrapped, "STATE_DIR", self.state),
              mock.patch.object(tidy_wrapped, "NOTIFIER_STATE_DIR", self.notifier)):
            result = invoke_cli(tidy_wrapped, lambda: tidy_wrapped.main([str(caller / relative)]),
                                [str(caller / relative)], environment, self.root)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(str(first.id), result.stderr)
        self.assertIn(str(second.id), result.stderr)
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}, before)

    def test_a_running_production_keeps_every_file(self) -> None:
        own = self.state_files("live")
        doc = self.doc("live", "running")
        result = self.run_tidy(doc)
        self.assertEqual(result.returncode, 1)
        self.assertIn("kept: ", result.stderr)
        self.assertIn("live-production.md: not wrapped", result.stderr)
        self.assertTrue(all(path.exists() for path in own))

    def test_wrap_removes_its_answered_history_and_keeps_another_productions(self) -> None:
        answered = self.write(self.state / "outstanding" / f"{self.owner('done').id}.answered.jsonl", '{"text":"answered question"}\n')
        other = self.write(self.state / "outstanding" / f"{self.owner('live').id}.answered.jsonl", '{"text":"keep this answer"}\n')
        before = other.read_bytes()
        result = self.run_tidy(self.doc("done", "wrapped"))
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "done: removed 1 state file\n", ""))
        self.assertFalse(answered.exists())
        self.assertEqual(other.read_bytes(), before)

    def test_a_wrapped_doc_whose_timer_remains_keeps_every_file(self) -> None:
        own = self.state_files("done")
        doc = self.doc("done", "wrapped")
        owner = staff.rename(self.owner("done").id, "renamed-owner")
        for name in (f"showrunner-{owner.id}",):
            with self.subTest(timer=name):
                timer = self.notifier / name
                timer.mkdir()
                result = self.run_tidy(doc)
                self.assertEqual(result.returncode, 1)
                self.assertIn("renamed-owner still has an update timer", result.stderr)
                self.assertTrue(all(path.exists() for path in own))
                timer.rmdir()

    def test_missing_or_unreadable_staff_keeps_every_file(self) -> None:
        own = self.state_files("done")
        doc = self.doc("done", "wrapped")
        record = self.root / "staff.json"
        record.unlink()
        for state, reason in (("missing", "No such file"), ("unreadable", "invalid staff JSON:")):
            with self.subTest(staff=state):
                if state == "unreadable":
                    _ = self.write(record, "{invalid")
                result = self.run_tidy(doc)
                self.assertEqual(result.returncode, 1)
                self.assertIn("kept: cannot read staff record", result.stderr)
                self.assertIn(reason, result.stderr)
                self.assertTrue(all(path.exists() for path in own))

    def test_a_staff_name_matching_a_shared_folder_removes_only_its_owned_state(self) -> None:
        shared = [self.write(self.state / name / "keep", "shared state\n")
                  for name in ("footers-off", "outstanding", "counts", "reports")]
        other = self.state_files("live")
        for path in shared:
            with self.subTest(name=path.parent.name):
                name = path.parent.name
                owner = self.owner(name)
                own = (*self.state_files(name), *(self.write(path, "state\n") for path in (
                    self.state / "outstanding" / f"{owner.id}.answered.jsonl",
                    self.state / "outstanding" / f"{owner.id}.history.jsonl",
                    self.state / "outstanding" / f"{owner.id}.lock",
                    self.state / "counts" / owner.id,
                    self.state / "reports" / f"{owner.id}.json")))
                result = self.run_tidy(self.doc(name, "wrapped"))
                self.assertEqual((result.returncode, result.stderr), (0, ""), result.stdout + result.stderr)
                self.assertFalse(any(path.exists() for path in own))
                self.assertTrue(all(path.exists() for path in other))
                self.assertTrue(all(path.parent.is_dir() for path in shared))
                self.assertEqual([path.read_text() for path in shared], ["shared state\n"] * len(shared))

    @process_boundary
    def test_a_refused_doc_does_not_stop_the_next(self) -> None:
        kept = self.state_files("live")
        removed = self.state_files("done")
        result = self.run_tidy(self.doc("live", "running"), self.doc("done", "wrapped"))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "done: removed 3 state files\n")
        self.assertTrue(all(path.exists() for path in kept))
        self.assertFalse(any(path.exists() for path in removed))

    def test_a_wrapped_production_with_nothing_left_says_so(self) -> None:
        result = self.run_tidy(self.doc("done", "wrapped"))
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "done: no state files\n", ""))


    def test_wrap_removes_only_the_owners_remote_mirrors(self) -> None:
        from scripts.production import tidy_wrapped
        doc = self.doc("done", "wrapped")
        mine = remote_copy_records.RemoteMirror(str(self.owner("done").id), copies.SelectedRepository("hana"), "mac", "mirror/done", "done-session")
        other = remote_copy_records.RemoteMirror("live", copies.SelectedRepository("hana"), "mac", "mirror/live", "live-session")
        with fake_remote_removal((mine, other)) as remove:
            _ = tidy_wrapped.tidy("done", doc)
        remove.assert_called_once_with(mine)
        self.assertEqual(copies.owned_remote_mirrors("live"), [other])

    def test_wrap_refuses_a_busy_remote_mirror_with_holder_and_path(self) -> None:
        from scripts.production import tidy_wrapped
        doc = self.doc("done", "wrapped")
        state = self.state_files("done")
        mirror = remote_copy_records.RemoteMirror(str(self.owner("done").id), copies.SelectedRepository("hana"), "mac", "mirror/done", "done-session")
        copies.register_remote(mirror)
        with copies.remote_lease(mirror):
            with self.assertRaisesRegex(tidy_wrapped.TidyRefused, "mirror/done.*done-session"):
                _ = tidy_wrapped.tidy("done", doc)
        self.assertTrue(all(path.exists() for path in state))
        self.assertTrue(remote_copy_records.remote_record_path(mirror).exists())

    def test_wrap_removes_an_idle_remote_mirror_through_the_remote_command(self) -> None:
        from scripts.production import tidy_wrapped
        doc = self.doc("done", "wrapped")
        mirror = remote_copy_records.RemoteMirror(str(self.owner("done").id), copies.SelectedRepository("hana"), "mac",
                                     str(self.root / "mirrors/done"), "done-session")
        with local_mirror_removal_transport(self.root):
            _ = write_config_fixture(Path(os.environ["CONF_DIR"]) / "mac_test.conf", "mirror_root=~/mirrors\n")
            _ = activate_fixture_receive(self.root)
            # A test runner such as bwrap shares this process group, and the mirror record keeps the
            # group of its publisher. A managed publisher has its own session, so no runner is in the lease group.
            published = process_supervisor.run([sys.executable, "-c", PUBLISH_MIRROR, json.dumps(
                [mirror.owner, mirror.repository.name, mirror.host, mirror.path, mirror.session])],
                timeout=TEST_HANG_GUARD_SECS, cwd=Path(__file__).resolve().parents[2])
            self.assertEqual(published.returncode, 0, published.stdout + published.stderr)
            _ = tidy_wrapped.tidy("done", doc)
        self.assertFalse(Path(mirror.path).exists())
        self.assertFalse(remote_copy_records.remote_record_path(mirror).exists())


if __name__ == "__main__":
    _ = unittest.main()

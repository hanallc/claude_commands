"""Test action storage and filing with fixture folders."""
from __future__ import annotations

import errno
import fcntl
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.console_text.test_support import accepting_console_text
from scripts.for_you import action
from scripts.lib import models_registry, nix_env, session_folder
from scripts.notify import review
from scripts.notify.test_review import FakeReviewer
from scripts.production import staff
from scripts.review_links.for_you import action_row

PRODUCE = Path(__file__).resolve().parents[2] / "commands" / "showrunner" / "produce.md"
APPROVES = "The team can resume the release."
AFTER_GO = "The team runs the release checks."
IF_NOTHING = "The release waits."
WORD_CARD_OPTIONS = ("--you-approve", APPROVES, "--after-go", AFTER_GO, "--if-nothing", IF_NOTHING)
DECISION = action.WordDecision(APPROVES, AFTER_GO, IF_NOTHING)


class ActionTests(unittest.TestCase):
    """Keep action records and filer output inside fixtures."""

    folder: Path = Path()
    store: action.ActionStore = action.ActionStore(Path())
    requester: staff.StaffRow = staff.StaffRow(staff.StaffId("11111111-1111-4111-8111-111111111111"), "unit", "builder",
        staff.ReportsTo(staff.StaffId("22222222-2222-4222-8222-222222222222")),
        current_session=staff.StaffId("33333333-3333-4333-8333-333333333333"), unit_type=staff.UnitDetails("direct"))
    retired_producer: staff.StaffRow = staff.StaffRow(
        staff.StaffId("77777777-7777-4777-8777-777777777777"), "producer", "builds", staff.STAFF_ROOT,
        current_session=staff.StaffId("88888888-8888-4888-8888-888888888888"), retirement=staff.RetiredProducer("fixture"))

    @override
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name) / "actions"
        self.store = action.ActionStore(self.folder)
        self.enterContext(patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.folder),
                                                  "NOTIFY_STATE_DIR": str(self.folder.parent / "notify")}))
        self.enterContext(staff.supplied_snapshot(staff.StaffSnapshot(())))

    def add(self, requester: str = "staff-a", dedupe: str = "access") -> action.UserAction:
        return self.store.add(title="Restore access", command="github-warmup", machine="natedev",
                              cwd="/fixture/repo", requested_by=requester, reason="The login requires the user.",
                              waits="The release check", concerns="admin-console", dedupe_key=dedupe)

    def cli(self, *arguments: str, runner: review.ProcessRunner | None = None) -> tuple[int, str]:
        output = io.StringIO()
        with redirect_stdout(output):
            if runner is None:
                with accepting_console_text():
                    result = action.main(list(arguments))
            else:
                result = action.main(list(arguments), runner=runner)
        return result, output.getvalue()

    def cli_add(self, reference: str, dedupe: str = "access", *, command: str = "github-warmup",
                runner: review.ProcessRunner | None = None, tab: str = "",
                item_options: tuple[str, ...] = ()) -> tuple[int, str]:
        tab_option = ("--tab", tab) if tab else ()
        with patch.object(action, "card_url", return_value="http://fixture/review"):
            return self.cli("add", "--title", "Restore access", "--command", command,
                "--machine", "natedev", "--cwd", "/fixture/repo", "--requested-by", reference,
                "--reason", "User access", "--waits", "Release", "--concerns", "console", "--dedupe-key", dedupe,
                *WORD_CARD_OPTIONS, *tab_option, *item_options, runner=runner)

    def test_cli_add_resolves_staff_references_and_preserves_service_keys(self) -> None:
        service = action.PRICE_READ_REQUESTER
        collision = replace(self.requester, id=staff.StaffId("44444444-4444-4444-8444-444444444444"), name=service,
                            current_session=staff.StaffId("55555555-5555-4555-8555-555555555555"))
        with staff.supplied_snapshot(staff.StaffSnapshot((self.requester, self.retired_producer, collision))):
            for reference, expected in (
                (self.requester.name, self.requester.id),
                (self.requester.current_session, self.requester.id),
                (self.requester.id, self.requester.id),
                (self.retired_producer.name, self.retired_producer.id),
                (self.retired_producer.id, self.retired_producer.id),
                (service, service),
            ):
                with self.subTest(reference=reference):
                    status, output = self.cli_add(reference, dedupe=reference)
                    self.assertEqual(status, 0)
                    key, _ = output.splitlines()
                    self.assertEqual(self.store.get(key).requested_by, expected)

    def test_cli_refuses_an_ambiguous_requester_before_add_or_withdraw(self) -> None:
        other = replace(self.requester, id=staff.StaffId("44444444-4444-4444-8444-444444444444"),
            parent=staff.ReportsTo(staff.StaffId("55555555-5555-4555-8555-555555555555")),
            current_session=staff.StaffId("66666666-6666-4666-8666-666666666666"))
        retained = replace(self.retired_producer, name=self.requester.name)
        for collision in (other, retained):
            with self.subTest(collision=collision.kind), staff.supplied_snapshot(
                    staff.StaffSnapshot((self.requester, collision))):
                existing = self.add(self.requester.id)
                legacy = self.add(self.requester.name)
                before = self.store.list()
                errors = io.StringIO()
                with redirect_stderr(errors):
                    added = self.cli_add(self.requester.name, dedupe="different")
                    withdrawn = self.cli("withdraw", "--id", existing.key, "--requested-by", self.requester.name,
                                         "--reason", "Cancel.")
                self.assertEqual((added, withdrawn), ((2, ""), (2, "")))
                line = "for-you: Ambiguous staff name 'builder'. Use a staff ID."
                self.assertEqual(errors.getvalue().splitlines(), [line, line])
                self.assertEqual(self.store.list(), before)
                with patch.object(staff, "snapshot", wraps=staff.snapshot) as read:
                    exact = self.cli("withdraw", "--id", legacy.key, "--requested-by", self.requester.name,
                                     "--reason", "Cancel.")
                self.assertEqual(exact, (0, legacy.key + "\n"))
                read.assert_not_called()
                self.assertEqual(self.store.get(legacy.key).status, "withdrawn")

        help_text = io.StringIO()
        with redirect_stdout(help_text), self.assertRaises(SystemExit) as help_exit:
            _ = action.main(["withdraw", "--help"])
        self.assertEqual(help_exit.exception.code, 0)
        self.assertIn("Match the stored key first, even if the staff name is ambiguous.",
                      " ".join(help_text.getvalue().split()))

    def test_cli_resolves_a_retained_producer_and_refuses_its_shared_name(self) -> None:
        producer = replace(self.retired_producer, name=self.requester.name)
        legacy = self.add(producer.name)
        with staff.supplied_snapshot(staff.StaffSnapshot((producer,))):
            with self.subTest(reference=producer.id):
                status, output = self.cli_add(producer.id)
                self.assertEqual((status, output.splitlines()[0]), (0, legacy.key))
            with self.subTest(reference=producer.name):
                status, output = self.cli_add(producer.name, dedupe="other")
                self.assertEqual(status, 0)
                self.assertEqual(self.store.get(output.splitlines()[0]).requested_by, producer.id)

        errors = io.StringIO()
        with self.subTest(reference="shared name"):
            before = self.store.list()
            with staff.supplied_snapshot(staff.StaffSnapshot((self.requester, producer))), redirect_stderr(errors):
                status, output = self.cli_add(producer.name, dedupe="shared")
            self.assertEqual((status, output), (2, ""))
            self.assertIn("Ambiguous staff name 'builder'.", errors.getvalue())
            self.assertEqual(self.store.list(), before)

    def test_cli_keeps_a_service_key_when_a_staff_name_matches(self) -> None:
        service_key = action.PRICE_READ_REQUESTER
        member = replace(self.requester, name=service_key)
        service = self.add(service_key)
        with staff.supplied_snapshot(staff.StaffSnapshot((member,))):
            status, output = self.cli_add(member.id)
            self.assertEqual(status, 0)
            staff_key = output.splitlines()[0]
            self.assertNotEqual(staff_key, service.key)
            self.assertEqual(self.store.get(staff_key).requested_by, member.id)
            status, output = self.cli_add(service_key, dedupe="service")
            self.assertEqual(status, 0)
            self.assertEqual(self.store.get(output.splitlines()[0]).requested_by, service_key)
            errors = io.StringIO()
            with redirect_stderr(errors):
                result = self.cli("withdraw", "--id", staff_key, "--requested-by", service_key, "--reason", "Cancel.")
            self.assertEqual(result, (2, ""))
            self.assertIn("Another requester owns this action.", errors.getvalue())
            self.assertEqual(self.store.get(staff_key).status, "open")

    def test_cli_withdraws_an_exact_key_without_reading_staff(self) -> None:
        for requester in (action.PRICE_READ_REQUESTER, self.requester.id):
            with self.subTest(requester=requester):
                existing = self.add(requester)
                errors = io.StringIO()
                with (patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("Staff is unavailable.")) as read,
                      redirect_stderr(errors)):
                    result = self.cli("withdraw", "--id", existing.key, "--requested-by", requester,
                                      "--reason", "Cancel.")
                self.assertEqual(result, (0, existing.key + "\n"), errors.getvalue())
                read.assert_not_called()
                self.assertEqual(self.store.get(existing.key).status, "withdrawn")

    def test_cli_withdraw_resolves_staff_id_and_legacy_requester_keys(self) -> None:
        with staff.supplied_snapshot(staff.StaffSnapshot((self.requester,))):
            for saved, reference in (
                (self.requester.id, self.requester.name),
                (self.requester.name, self.requester.name),
                (self.requester.name, self.requester.id),
                (self.requester.name, self.requester.current_session),
            ):
                with self.subTest(saved=saved, reference=reference):
                    old = self.add(saved)
                    errors = io.StringIO()
                    with redirect_stderr(errors):
                        result = self.cli("withdraw", "--id", old.key, "--requested-by", reference, "--reason", "Cancel.")
                    self.assertEqual(result, (0, old.key + "\n"), errors.getvalue())
                    retained = self.store.get(old.key)
                    self.assertEqual((retained.status, retained.requested_by), ("withdrawn", saved))
        with self.subTest(staff="unavailable"):
            old = self.add(self.requester.id)
            with patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("Staff is unavailable.")) as read:
                result = self.cli("withdraw", "--id", old.key, "--requested-by", self.requester.id, "--reason", "Cancel.")
            self.assertEqual(result, (0, old.key + "\n"))
            read.assert_not_called()
            self.assertEqual(self.store.get(old.key).status, "withdrawn")

    def test_cli_add_deduplicates_a_legacy_action_by_staff_id(self) -> None:
        old = self.store.add(title="Restore access", command="go (type in the fusion tab)", machine="natedev",
                             cwd="/fixture/repo", requested_by=self.requester.name, reason="Wait for access.",
                             waits="Release check", concerns="console", dedupe_key="access")
        path = self.folder / (action.action_id(old.key) + ".json")
        legacy = {name: value for name, value in old.record_fields().items()
                  if name not in ("decision", "tab")}
        _ = path.write_text(json.dumps(legacy), encoding="utf-8")
        with staff.supplied_snapshot(staff.StaffSnapshot((self.requester,))):
            status, output = self.cli_add(self.requester.id, command="go", tab="fusion")
            self.assertEqual(status, 0)
            self.assertEqual(output.splitlines()[0], old.key)
            saved = self.store.get(old.key)
            self.assertEqual(self.store.list(), (saved,))
            self.assertEqual((saved.created_at, saved.requested_by), (old.created_at, old.requested_by))
            self.assertGreater(saved.updated_at, old.updated_at)
            row = action_row(saved, self.requester.name)
            self.assertEqual((row.command, row.decision, row.tab), ("go", DECISION, "fusion"))
            before = path.read_bytes(), path.stat().st_mtime_ns
            self.assertEqual(self.cli_add(self.requester.id, command="go", tab="fusion"), (status, output))
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_add_and_list_retained_records(self) -> None:
        self.assertEqual(self.store.list(), ())
        self.assertFalse(self.folder.exists())
        first = self.add()
        second = self.add(dedupe="release")
        self.assertEqual(action.ActionStore().folder, self.folder)
        self.assertEqual(self.store.list(), (first, second))
        self.assertEqual(first.status, "open")
        self.assertEqual(first.completion, "manual")
        self.assertEqual(first.created_at, first.updated_at)
        self.assertEqual((self.folder / (action.action_id(first.key) + ".json")).stat().st_mode & 0o777, 0o600)
        path = self.folder / f"{action.action_id(first.key)}.json"
        legacy = {field: value for field, value in first.record_fields().items()
                  if field not in ("decision", "tab")}
        self.assertNotIn("item", legacy)
        _ = path.write_text(json.dumps(legacy), encoding="utf-8")
        saved = self.store.get(first.key)
        self.assertEqual((saved.decision, saved.tab), (None, ""))
        self.assertIs(saved.item, action.NoActionListItem.ABSENT)
        self.assertEqual(saved.clear_revision(), first.clear_revision())
        self.assertEqual(self.store.list(), (first, second))

    def test_cli_add_saves_a_list_item_on_the_open_action(self) -> None:
        status, output = self.cli_add("staff-a")
        self.assertEqual(status, 0)
        key = output.splitlines()[0]
        first = self.store.get(key)
        self.assertIs(first.item, action.NoActionListItem.ABSENT)

        self.assertEqual(self.cli_add("staff-a", item_options=("--item", "L2403")), (0, output))
        linked = self.store.get(key)
        self.assertEqual(linked.item, action.ActionListItem(2403))
        self.assertNotEqual(linked.clear_revision(), first.clear_revision())
        self.assertEqual(self.cli("list", "--json"), (0, json.dumps([linked.record_fields()]) + "\n"))
        path = self.folder / f"{action.action_id(key)}.json"
        self.assertEqual(cast(dict[str, object], json.loads(path.read_bytes()))["item"], "L2403")
        self.assertEqual(self.cli_add("staff-a"), (0, output))
        self.assertEqual(self.store.get(key), linked)

        for bad in ("", "L0", "L02403", "L2403/1"):
            with self.subTest(item=bad), redirect_stderr(io.StringIO()):
                self.assertEqual(self.cli_add("staff-a", item_options=("--item", bad)), (2, ""))
                self.assertEqual(self.store.get(key), linked)

        self.assertEqual(self.cli_add("staff-a", item_options=("--item", "L131")), (0, output))
        done = self.store.mark_done(key, evidence="Confirmed.")
        self.assertEqual((done.item, self.store.get(key).item), (action.ActionListItem(131), done.item))

    def test_add_and_read_an_automatic_action(self) -> None:
        opened = self.store.add(title="Restore access", command="github-warmup", machine="natedev",
                                cwd="/fixture/repo", requested_by="staff-a", reason="The login requires the user.",
                                waits="The release check", concerns="admin-console", dedupe_key="access",
                                completion="automatic")
        self.assertEqual(opened.completion, "automatic")
        self.assertEqual(self.store.list(), (opened,))

    def test_an_unresolved_home_raises_an_action_store_error(self) -> None:
        folder = "~missing-fixture-user/actions"
        with (patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": folder}),
              patch("pwd.getpwnam", side_effect=KeyError("missing-fixture-user")),
              self.assertRaisesRegex(action.ActionStoreError, "Cannot expand the action folder")):
            _ = action.ActionStore()

    def test_dedupe_preserves_existing_open_action(self) -> None:
        first = self.add()
        path = self.folder / (action.action_id(first.key) + ".json")
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.assertEqual(self.add(), first)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertNotEqual(self.add("staff-b").key, first.key)
        changed = self.store.add(title="Finish the release", command="go", machine="mac", cwd="/fixture/new",
                                 requested_by=first.requested_by, reason="Only you can approve.", waits="Release",
                                 concerns="release", dedupe_key=first.dedupe_key, key=first.key, decision=DECISION, tab="fusion")
        self.assertEqual(self.store.get(first.key), changed)
        self.assertEqual(changed, replace(first, title="Finish the release", command="go", machine="mac",
                                          cwd="/fixture/new", reason="Only you can approve.", waits="Release",
                                          concerns="release", decision=DECISION, tab="fusion", updated_at=changed.updated_at))
        self.assertGreater(changed.updated_at, first.updated_at)

    def test_concurrent_adds_share_one_open_action(self) -> None:
        def add_one(_: int) -> action.UserAction:
            return self.add()

        with ThreadPoolExecutor(max_workers=4) as workers:
            records = tuple(workers.map(add_one, range(8)))
        self.assertEqual(len({record.key for record in records}), 1)
        self.assertEqual(len(self.store.list()), 1)

    def test_withdraw_records_reason_and_allows_new_request(self) -> None:
        first = self.add()
        result = self.store.withdraw(first.key, requested_by="staff-a", reason="The release was cancelled.")
        self.assertEqual(result.status, "withdrawn")
        self.assertEqual(result.withdraw_reason, "The release was cancelled.")
        self.assertEqual(result.completed_at, "")
        self.assertNotEqual(self.add().key, first.key)
        self.assertEqual(len(self.store.list()), 2)

    def test_cross_requester_withdraw_refuses_before_write(self) -> None:
        first = self.add()
        with self.assertRaisesRegex(action.ActionStoreError, "Another requester"):
            _ = self.store.withdraw(first.key, requested_by="staff-b", reason="Cancel.")
        self.assertEqual(self.store.list(), (first,))

    def test_manual_done_preserves_evidence_and_is_idempotent(self) -> None:
        first = self.add()
        result = self.store.mark_done(first.key, evidence="The user confirmed access.")
        self.assertEqual(result.status, "done")
        self.assertEqual(result.completed_at, result.updated_at)
        self.assertEqual(result.evidence, "The user confirmed access.")
        self.assertEqual(self.store.mark_done(first.key, evidence="A repeated confirmation."), result)
        self.assertNotEqual(self.add().key, first.key)

    def test_terminal_states_refuse_other_transitions(self) -> None:
        first = self.add()
        _ = self.store.withdraw(first.key, requested_by="staff-a", reason="Cancel.")
        with self.assertRaises(action.ActionStoreError):
            _ = self.store.mark_done(first.key, evidence="Confirmed.")
        second = self.add()
        _ = self.store.mark_done(second.key, evidence="Confirmed.")
        with self.assertRaises(action.ActionStoreError):
            _ = self.store.withdraw(second.key, requested_by="staff-a", reason="Cancel.")

    def test_atomic_replace_holds_the_shared_write_lock(self) -> None:
        first = self.add()
        path = self.folder / (action.action_id(first.key) + ".json")
        original_replace = os.replace
        calls: list[str] = []

        def replace(source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
            self.assertEqual(Path(target), path)
            self.assertEqual(action.UserAction.decode(path.read_text()).status, "open")
            self.assertEqual(action.UserAction.decode(Path(source).read_text()).status, "done")
            self.assertEqual(Path(source).parent, path.parent)
            with (self.folder / ".lock").open("a") as lock:
                with self.assertRaises(OSError) as caught:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertIn(caught.exception.errno, (errno.EAGAIN, errno.EACCES))
            calls.append(str(target))
            original_replace(source, target)

        with patch.object(os, "replace", side_effect=replace):
            _ = self.store.mark_done(first.key, evidence="Confirmed.")
        self.assertEqual(calls, [str(path)])
        self.assertEqual(list(self.folder.glob("*.tmp")), [])

    def test_failed_replace_retains_previous_record(self) -> None:
        first = self.add()
        with patch.object(os, "replace", side_effect=OSError("Fixture replacement failure.")):
            with self.assertRaises(OSError):
                _ = self.store.mark_done(first.key, evidence="Confirmed.")
        self.assertEqual(self.store.list(), (first,))
        self.assertEqual(list(self.folder.glob("*.tmp")), [])

    def test_damaged_record_refuses_read_and_dedupe(self) -> None:
        first = self.add()
        path = self.folder / (action.action_id(first.key) + ".json")
        _ = path.write_text("{damaged", encoding="utf-8")
        with self.assertRaisesRegex(action.ActionStoreError, path.name):
            _ = self.store.list()
        with self.assertRaises(action.ActionStoreError):
            _ = self.add()

    def test_invalid_fields_and_filename_refuse_read(self) -> None:
        first = self.add()
        path = self.folder / (action.action_id(first.key) + ".json")
        for field, value in (("version", 2), ("title", 3), ("status", "bad"), ("completed_at", "bad"),
                             ("created_at", "2026-11-17T00:00:00"), ("cwd", "relative"),
                             ("decision", 3), ("decision", {"approves": APPROVES}),
                             ("decision", {"approves": 3, "after_go": AFTER_GO, "if_nothing": IF_NOTHING}),
                             ("decision", {"approves": APPROVES, "after_go": 3, "if_nothing": IF_NOTHING}),
                             ("decision", {"approves": APPROVES, "after_go": AFTER_GO, "if_nothing": 3}),
                             ("decision", {"approves": APPROVES, "after_go": AFTER_GO, "if_nothing": " "}), ("tab", 3),
                             ("item", "L0"), ("item", 2403), ("item", None)):
            with self.subTest(field=field, value=value):
                _ = path.write_text(json.dumps({**first.record_fields(), field: value}))
                with self.assertRaises(action.ActionStoreError):
                    _ = self.store.list()
        _ = path.write_text(json.dumps(first.record_fields()))
        _ = path.rename(self.folder / "wrong.json")
        with self.assertRaisesRegex(action.ActionStoreError, "filename"):
            _ = self.store.list()

    def test_display_read_accepts_only_the_damaged_creation_field(self) -> None:
        first = self.add()
        path = self.folder / (action.action_id(first.key) + ".json")
        damaged = {**first.record_fields(), "created_at": "bad time"}
        _ = path.write_text(json.dumps(damaged), encoding="utf-8")
        read, = self.store.list(allow_invalid_created_at=True)
        self.assertEqual((read.key, read.created_at, read.updated_at), (first.key, "", first.updated_at))
        with self.assertRaises(action.ActionStoreError):
            _ = self.store.mark_done(first.key, evidence="Confirmed.")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), damaged)
        _ = path.write_text(json.dumps({**damaged, "updated_at": "bad time"}), encoding="utf-8")
        with self.assertRaises(action.ActionStoreError):
            _ = self.store.list(allow_invalid_created_at=True)

    def test_empty_evidence_reason_and_path_traversal_are_refused(self) -> None:
        first = self.add()
        with self.assertRaises(action.ActionStoreError):
            _ = self.store.mark_done(first.key, evidence=" ")
        with self.assertRaises(action.ActionStoreError):
            _ = self.store.withdraw(first.key, requested_by="staff-a", reason=" ")
        with self.assertRaises(action.ActionStoreError):
            _ = self.store.mark_done("../other", evidence="Confirmed.")

    def test_cli_add_list_and_withdraw_never_execute_command(self) -> None:
        destination = "http://fixture/console/?page=for-you"
        with patch.object(action, "card_url", return_value=destination), \
                patch("subprocess.run", side_effect=AssertionError("The filer executed a command.")):
            result, output = self.cli("add", "--title", "Restore access", "--command", "never-run-this",
                                      "--machine", "mac", "--cwd", "/fixture/repo", "--requested-by", "staff-a",
                                      "--reason", "User access", "--waits", "Release", "--concerns", "console",
                                      "--dedupe-key", "access", *WORD_CARD_OPTIONS)
            self.assertEqual(result, 0)
            key, url = output.splitlines()
            self.assertEqual(url, destination)
            result, output = self.cli("list", "--json")
            self.assertEqual(result, 0)
            records = cast(list[dict[str, object]], json.loads(output))
            self.assertEqual(records[0]["command"], "never-run-this")
            self.assertEqual((records[0]["decision"], records[0]["tab"]), (asdict(DECISION), ""))
            for index, (command, tab, expected_tab) in enumerate((
                ("yes", "fusion", "fusion"),
                ("go", " fusion TAB ", "fusion"),
                ("printf '%s' 'run in unit tests for tab completion'", "hana", "hana"),
                ("git log --oneline", "release", "release"),
            )):
                with self.subTest(command=command, tab=tab):
                    code, receipt = self.cli_add("staff-a", dedupe=f"command-{index}", command=command, tab=tab)
                    self.assertEqual(code, 0)
                    saved = self.store.get(receipt.splitlines()[0])
                    self.assertEqual((saved.command, saved.decision, saved.tab), (command, DECISION, expected_tab))
            self.assertEqual(self.cli("withdraw", "--id", key, "--requested-by", "staff-a", "--reason", "Cancel."),
                             (0, key + "\n"))
        errors = io.StringIO()
        with redirect_stderr(errors):
            result, _ = self.cli("withdraw", "--id", key, "--requested-by", "staff-b", "--reason", "Cancel.")
        self.assertEqual(result, 2)
        self.assertIn("Another requester", errors.getvalue())

    def test_cli_add_refuses_tab_directions_and_reports_text_check_failures(self) -> None:
        for command in ("yes (type in the hana tab)", "yes (type this in the fusion tab)",
                        "go (type the command in the fusion tab)", "paste into the sdlc tab: go",
                        "go in the admin-console tab", "go INTO the Release Control TAB"):
            with self.subTest(command=command), redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(self.cli_add("staff-a", command=command, tab="fusion"), (2, ""))
                self.assertEqual(errors.getvalue().splitlines(), ["for-you: Put the tab in --tab, not in the command."])
                self.assertEqual(self.store.list(), ())

        root = self.folder.parent
        environment = {session_folder.ROOT_ENV: str(root / "sessions")}
        with (patch.object(review, "GUIDE", root),
              patch.object(review, "review_timeout_seconds", return_value=10.0),
              patch.object(review, "reviewer_environment", return_value=(environment, "fixture")),
              patch.object(review, "reviewer_binary", return_value=review.ResolvedReviewerBinary(root / "claude")),
              patch.object(nix_env, "ensure", return_value=nix_env.NoEnvrc(environment)),
              patch.object(models_registry, "claude_model", return_value="opus")):
            for unavailable in (False, True):
                reviewed: list[str] = []

                def runner(argv: list[str], *, timeout: float,
                           env: dict[str, str]) -> subprocess.CompletedProcess[str]:
                    text = ""
                    if Path(argv[0]).name == "claude":
                        text = argv[-1].split("\nDraft:\n", 1)[1].rsplit("\nRevision:", 1)[0]
                        reviewed.append(text)
                    failed = text in (APPROVES, IF_NOTHING)
                    response = FakeReviewer({
                        "verdict": "rewrite" if failed else "send", "title": "", "action": None,
                        "body": "The release needs your approval." if failed else text, "questions": [],
                        "failed_rules": [{"rule": "console-standard-5", "quote": text}] if failed else [],
                    }, failure="timeout" if unavailable else "none")
                    return response(argv, timeout=timeout, env=env)

                verdict_store = root / "notify" / ("unavailable" if unavailable else "available")
                with (self.subTest(unavailable=unavailable),
                      patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(verdict_store)}),
                      patch.object(action, "card_url", return_value="http://fixture/review"),
                      redirect_stderr(io.StringIO()) as errors):
                    code, output = self.cli_add("staff-a", command="go", runner=runner, tab="fusion")
                    self.assertEqual(reviewed, [APPROVES, AFTER_GO, IF_NOTHING])
                    if unavailable:
                        self.assertEqual((code, errors.getvalue()), (0, ""))
                        self.assertIn("http://fixture/review", output)
                        saved, = self.store.list()
                        self.assertEqual(saved.decision, DECISION)
                        records = (verdict_store / "review.jsonl").read_text().splitlines()
                        self.assertEqual([json.loads(line)["verdict"] for line in records], ["unreviewed: timeout"] * 3)
                    else:
                        self.assertEqual((code, output), (2, ""))
                        self.assertIn(f"--you-approve: console-standard-5: {APPROVES}", errors.getvalue())
                        self.assertIn(f"--if-nothing: console-standard-5: {IF_NOTHING}", errors.getvalue())
                        self.assertNotIn("--after-go:", errors.getvalue())
                        self.assertEqual(self.store.list(), ())

    def test_cli_add_accepts_an_edit_after_one_model_refusal(self) -> None:
        revised = "You approve access for the release."
        arguments = ("add", "--title", "Restore access", "--command", "go", "--machine", "natedev",
                     "--cwd", "/fixture/repo", "--requested-by", self.requester.id, "--reason", "User access",
                     "--waits", "Release", "--concerns", "console", "--dedupe-key", "access",
                     "--you-approve", revised, "--after-go", AFTER_GO, "--if-nothing", IF_NOTHING)

        def unused_runner(*_args: object, **_options: object) -> subprocess.CompletedProcess[str]:
            raise AssertionError("Use the fixture verdict")

        with (staff.supplied_snapshot(staff.StaffSnapshot((self.requester,))),
              patch.object(action, "card_url", return_value="http://fixture/review"),
              patch.object(review, "review_question",
                           return_value=review.QuestionReviewFailed("", ("Name what the user approves.",))) as reader,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(self.cli_add(self.requester.name, command="go", runner=unused_runner), (2, ""))
            self.assertIn("Name what the user approves.", errors.getvalue())
            self.assertEqual(self.store.list(), ())
            status, _ = self.cli(*arguments, runner=unused_runner)
            self.assertEqual(status, 0, errors.getvalue())
            self.assertEqual(reader.call_count, 3)
        saved, = self.store.list()
        self.assertEqual(saved.decision, action.WordDecision(revised, AFTER_GO, IF_NOTHING))

    def test_a_fixed_rule_refusal_of_a_card_is_its_one_refusal(self) -> None:
        """List 2237: the first refusal also gives the review, and then each sentence can change."""
        def cli_add(approves: str, after_go: str) -> tuple[int, str]:
            return self.cli("add", "--title", "Restore access", "--command", "go", "--machine", "natedev",
                            "--cwd", "/fixture/repo", "--requested-by", self.requester.id, "--reason", "User access",
                            "--waits", "Release", "--concerns", "console", "--dedupe-key", "access",
                            "--you-approve", approves, "--after-go", after_go, "--if-nothing", IF_NOTHING,
                            runner=unused_runner)

        def unused_runner(*_args: object, **_options: object) -> subprocess.CompletedProcess[str]:
            raise AssertionError("Use the fixture verdict")

        def answer(_key: review.QuestionKey, words: str, **_options: object) -> review.QuestionOutcome:
            if words == AFTER_GO:
                return review.QuestionAccepted(words)
            return review.QuestionReviewFailed(words, ("Name what the user approves.",))

        with (staff.supplied_snapshot(staff.StaffSnapshot((self.requester,))),
              patch.object(action, "card_url", return_value="http://fixture/review"),
              patch.object(review, "rewrite_console_text", return_value="no rewrite"),
              patch.object(review, "review_question", side_effect=answer) as reader,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(cli_add("You approve the access in /tmp/access.toml.", AFTER_GO)[0], 2)
            self.assertIn("--you-approve: omit-file-path: /tmp/access.toml", errors.getvalue())
            self.assertIn("--you-approve: Name what the user approves.", errors.getvalue())
            self.assertEqual(reader.call_count, 3)
            revised = "You approve access for the release."
            self.assertEqual(cli_add(revised, "Read /tmp/access.toml.")[0], 2)
            self.assertIn("--after-go: ", errors.getvalue())
            after_go = "The release starts and uses your access."
            self.assertEqual(cli_add(revised, after_go)[0], 0, errors.getvalue())
            self.assertEqual(reader.call_count, 3)
        saved, = self.store.list()
        self.assertEqual(saved.decision, action.WordDecision(revised, after_go, IF_NOTHING))

    def test_the_showrunner_word_wait_in_produce_md_files_and_withdraws_an_action(self) -> None:
        words = {"name": "hana", "exact words": "yes", "host": "natedev", "cwd": "/fixture/repo",
                 "staff id": self.requester.id, "why only the user": "Auto mode refused the resume.",
                 "what waits": "13 hana units paused", "production": "hana", "topic": "resume",
                 "why": "The word arrived.", "what you approve": APPROVES, "what happens after go": AFTER_GO,
                 "what happens if you do nothing": IF_NOTHING}

        root = self.folder.parent
        home = root / "home"
        installed = home / ".claude"
        shim = installed / "scripts/lib/py"
        checkout = PRODUCE.parents[2]
        shim.parent.mkdir(parents=True)
        _ = shim.write_text(
            f"#!{sys.executable} -IB\n"
            + "from pathlib import Path\nimport sys\n"
            + "assert Path.cwd() == Path(__file__).resolve().parents[2]\n"
            + "assert sys.argv[1:3] == ['-m', 'scripts.for_you.action']\n"
            + f"sys.argv[0] = {str(checkout / 'scripts/for_you/action.py')!r}\n"
            + f"sys.path.insert(0, {str(checkout)!r})\n"
            + "from scripts.console_text.test_support import accepting_console_text\n"
            + "from scripts.for_you import action\n"
            + "with accepting_console_text():\n"
            + "    raise SystemExit(action.main(sys.argv[3:]))\n",
            encoding="utf-8",
        )
        shim.chmod(0o700)
        staff_file = root / "staff.json"
        parent = self.requester.parent
        assert isinstance(parent, staff.ReportsTo)
        showrunner = staff.StaffRow(parent.id, "showrunner", "release", staff.STAFF_ROOT, current_session=parent.id)
        _ = staff_file.write_text(json.dumps({"schema": 2, "rows": [showrunner.to_json(), self.requester.to_json()]}),
                                  encoding="utf-8")
        environment = {**os.environ, "HOME": str(home), "STAFF_FILE": str(staff_file),
                       "REVIEW_LINKS_HOST": "fixture.invalid", "REVIEW_LINKS_ROOT": str(root / "reviews")}
        document = PRODUCE.read_text(encoding="utf-8")

        def run_documented(operation: str) -> str:
            found = re.search(r"`(env -C ~/\.claude ~/\.claude/scripts/lib/py -m scripts\.for_you\.action "
                              + rf"{operation} [^`]*)`", document)
            assert found is not None, operation
            arguments = shlex.split(re.sub(r"<([^<>]+)>", lambda part: words[part[1]], found[1]))
            arguments = [str(home / argument[2:]) if argument.startswith("~/") else argument
                         for argument in arguments]
            result = subprocess.run(arguments, cwd=root, env=environment, capture_output=True,
                                    text=True, check=False, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        key, _ = run_documented("add").splitlines()
        record = self.store.get(key)
        self.assertEqual((record.status, record.command, record.waits), ("open", "yes", "13 hana units paused"))
        self.assertEqual((record.decision, record.tab), (DECISION, "hana"))
        words["key"] = key
        self.assertEqual(run_documented("withdraw").strip(), key)
        self.assertEqual(self.store.get(key).status, "withdrawn")

    def test_card_url_uses_existing_origin_and_opens_needs_me(self) -> None:
        from scripts.review_links import review_link

        with patch.object(review_link, "review_root", return_value=self.folder), \
                patch.dict(os.environ, {"REVIEW_LINKS_HOST": "fixture.invalid"}):
            url = action.card_url()
        self.assertRegex(url, r"^http://fixture\.invalid:\d+/console/\?page=studio&at\.studio=%2Fconsole%2Fstudio\.html%23show%3Dneeds-me$")
        self.assertFalse(self.folder.exists())


if __name__ == "__main__":
    _ = unittest.main()

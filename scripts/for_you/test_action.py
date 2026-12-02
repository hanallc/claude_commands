"""Test action storage and filing with fixture folders."""
from __future__ import annotations

import errno
import fcntl
import io
import json
import os
import re
import shlex
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from scripts.for_you import action
from scripts.production import staff

PRODUCE = Path(__file__).resolve().parents[2] / "commands" / "showrunner" / "produce.md"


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
        self.enterContext(patch.dict(os.environ, {"FOR_YOU_ACTIONS_DIR": str(self.folder)}))
        self.enterContext(staff.supplied_snapshot(staff.StaffSnapshot(())))

    def add(self, requester: str = "staff-a", dedupe: str = "access") -> action.UserAction:
        return self.store.add(title="Restore access", command="github-warmup", machine="natedev",
                              cwd="/fixture/repo", requested_by=requester, reason="The login requires the user.",
                              waits="The release check", concerns="admin-console", dedupe_key=dedupe)

    def cli(self, *arguments: str) -> tuple[int, str]:
        output = io.StringIO()
        with redirect_stdout(output):
            result = action.main(list(arguments))
        return result, output.getvalue()

    def cli_add(self, reference: str, dedupe: str = "access") -> tuple[int, str]:
        with patch.object(action, "card_url", return_value="http://fixture/review"):
            return self.cli("add", "--title", "Restore access", "--command", "github-warmup",
                "--machine", "natedev", "--cwd", "/fixture/repo", "--requested-by", reference,
                "--reason", "User access", "--waits", "Release", "--concerns", "console", "--dedupe-key", dedupe)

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
        service_key = "aws-unit"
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
        for requester in ("aws-unit", self.requester.id):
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
        old = self.add(self.requester.name)
        path = self.folder / (action.action_id(old.key) + ".json")
        before = path.read_bytes()
        with staff.supplied_snapshot(staff.StaffSnapshot((self.requester,))):
            status, output = self.cli_add(self.requester.id)
        self.assertEqual(status, 0)
        self.assertEqual(output.splitlines()[0], old.key)
        self.assertEqual(self.store.list(), (old,))
        self.assertEqual(path.read_bytes(), before)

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
                             ("created_at", "2026-11-17T00:00:00"), ("cwd", "relative")):
            with self.subTest(field=field):
                _ = path.write_text(json.dumps({**asdict(first), field: value}))
                with self.assertRaises(action.ActionStoreError):
                    _ = self.store.list()
        _ = path.write_text(json.dumps(asdict(first)))
        _ = path.rename(self.folder / "wrong.json")
        with self.assertRaisesRegex(action.ActionStoreError, "filename"):
            _ = self.store.list()

    def test_empty_evidence_reason_and_path_traversal_are_refused(self) -> None:
        first = self.add()
        with self.assertRaises(action.ActionStoreError):
            _ = self.store.mark_done(first.key, evidence=" ")
        with self.assertRaises(action.ActionStoreError):
            _ = self.store.withdraw(first.key, requested_by="staff-a", reason=" ")
        with self.assertRaises(action.ActionStoreError):
            _ = self.store.mark_done("../other", evidence="Confirmed.")

    def test_cli_add_list_and_withdraw_never_execute_command(self) -> None:
        def card_url(key: str) -> str:
            return "http://fixture/review?item=" + key

        with patch.object(action, "card_url", side_effect=card_url), \
                patch("subprocess.run", side_effect=AssertionError("The filer executed a command.")):
            result, output = self.cli("add", "--title", "Restore access", "--command", "never-run-this",
                                      "--machine", "mac", "--cwd", "/fixture/repo", "--requested-by", "staff-a",
                                      "--reason", "User access", "--waits", "Release", "--concerns", "console",
                                      "--dedupe-key", "access")
            self.assertEqual(result, 0)
            key, url = output.splitlines()
            self.assertIn(key, url)
            result, output = self.cli("list", "--json")
            self.assertEqual(result, 0)
            records = cast(list[dict[str, object]], json.loads(output))
            self.assertEqual(records[0]["command"], "never-run-this")
            self.assertEqual(self.cli("withdraw", "--id", key, "--requested-by", "staff-a", "--reason", "Cancel."),
                             (0, key + "\n"))
        errors = io.StringIO()
        with redirect_stderr(errors):
            result, _ = self.cli("withdraw", "--id", key, "--requested-by", "staff-b", "--reason", "Cancel.")
        self.assertEqual(result, 2)
        self.assertIn("Another requester", errors.getvalue())

    def test_the_showrunner_word_wait_in_produce_md_files_and_withdraws_an_action(self) -> None:
        words = {"name": "hana", "exact words": "yes", "host": "natedev", "cwd": "/fixture/repo",
                 "staff id": self.requester.id, "why only the user": "Auto mode refused the resume.",
                 "what waits": "13 hana units paused", "production": "hana", "topic": "resume",
                 "why": "The word arrived."}

        def documented(operation: str) -> list[str]:
            found = re.search(rf"`~/\.claude/scripts/lib/py -m scripts\.for_you\.action ({operation} [^`]*)`",
                              PRODUCE.read_text(encoding="utf-8"))
            assert found is not None, operation
            return shlex.split(re.sub(r"<([^<>]+)>", lambda part: words.get(part[1], part[0]), found[1]))

        with staff.supplied_snapshot(staff.StaffSnapshot((self.requester,))), \
                patch.object(action, "card_url", return_value="http://fixture/review"):
            result, output = self.cli(*documented("add"))
            self.assertEqual(result, 0)
            key, _ = output.splitlines()
            record = self.store.get(key)
            self.assertEqual((record.status, record.command, record.waits),
                             ("open", "yes (type in the hana tab)", "13 hana units paused"))
            arguments = documented("withdraw")
            self.assertIn("<key>", arguments)
            result, _ = self.cli(*(key if argument == "<key>" else argument for argument in arguments))
            self.assertEqual(result, 0)
            self.assertEqual(self.store.get(key).status, "withdrawn")

    def test_card_url_uses_existing_review_path_and_encoded_key(self) -> None:
        from scripts.review_links import review_link

        key = "action/00000000-0000-0000-0000-000000000001"
        with patch.object(review_link, "review_root", return_value=self.folder), \
                patch.dict(os.environ, {"REVIEW_LINKS_HOST": "fixture.invalid"}):
            url = action.card_url(key)
        self.assertIn("/console/review.html?type=for-you&show=open&item=action%2F", url)
        self.assertFalse(self.folder.exists())


if __name__ == "__main__":
    _ = unittest.main()

"""Prove branch selection and deletion with scratch records and a bare origin."""
from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from http.client import HTTPConnection, RemoteDisconnected
from pathlib import Path
from queue import Queue
from typing import cast, override
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit
from uuid import NAMESPACE_URL, uuid4, uuid5

from scripts.accounts import accounts
from scripts.agents import remote
from scripts.lib import atomic_file, file_lock, origin_deletion
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import investigation, record_store, staff
from scripts.production.staff_test_support import fixture_member
from scripts.review_links import branch_page, change_page, page_frame, serve
from scripts.review_links.server_test_support import started_review_server
from scripts.review_links.test_change_page import fail_native_receipt_publication


class BranchForm(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.offered: list[str] = []
        self.checked: list[str] = []
        self.token: str = ""

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        if tag == "input" and fields.get("name") == "branch":
            self.offered.append(fields.get("value") or "")
            if "checked" in fields:
                self.checked.append(fields.get("value") or "")
        if tag == "input" and fields.get("name") == "token":
            self.token = fields.get("value") or ""


@dataclass(frozen=True)
class ScratchBranches:
    root: Path
    repository: Path
    origin: Path
    history: Path
    staff_file: Path
    live_worktree: Path
    merges: dict[str, str]
    publisher: staff.StaffId

    def command(self, *arguments: str) -> str:
        result = subprocess.run(["git", "-C", str(self.repository), *arguments],
                                capture_output=True, text=True, check=False)
        if result.returncode:
            raise AssertionError(f"git {' '.join(arguments)}: {result.stderr}")
        return result.stdout.strip()

    def remote_names(self) -> set[str]:
        return {line.split()[1].removeprefix("refs/heads/")
                for line in self.command("ls-remote", "--heads", "origin").splitlines()}

    def rows(self) -> tuple[branch_page.MergedUnitBranch, ...]:
        return tuple(row for row in self.listing().rows if isinstance(row, branch_page.MergedUnitBranch))

    def listing(self) -> branch_page.BranchListing:
        return branch_page.list_branches(self.repository, staff.snapshot(), (self.history,))

    def page(self) -> branch_page.BranchPage:
        url = branch_page.publish(self.repository)
        return branch_page.page_at(self.root / "reviews", urlsplit(url).path)


@contextmanager
def scratch_branches() -> Generator[ScratchBranches, None, None]:
    with tempfile.TemporaryDirectory(prefix="branch-page-test-") as temporary, ExitStack() as stack:
        root = Path(temporary)
        stack.enter_context(patch.dict(os.environ, {
            **fixture_git_environment(root), "GIT_ALLOW_PROTOCOL": "file", "SHOWRUNNER_STATE_DIR": str(root / "state"),
        }, clear=True))
        repository, origin = root / "repository", root / "origin.git"
        repository.mkdir()
        history = root / "history"
        (history / "runs").mkdir(parents=True)
        publisher = staff.StaffId(str(uuid5(NAMESPACE_URL, str(root / "production.md"))))
        fixture = ScratchBranches(root, repository, origin, history, root / "staff.json", root / "live", {}, publisher)
        _ = fixture.command("init", "-b", "main")
        _ = fixture.command("config", "user.name", "Branch test")
        _ = fixture.command("config", "user.email", "branch@example.invalid")
        _ = fixture.command("config", "commit.gpgsign", "false")
        _ = fixture.command("init", "--bare", str(origin))
        _ = fixture.command("remote", "add", "origin", str(origin))
        _ = fixture.command("commit", "--allow-empty", "-m", "Initial commit")
        initial = fixture.command("rev-parse", "HEAD")
        foreign = root / "other-repository"
        _ = fixture.command("init", str(foreign))
        _ = fixture.command("-C", str(foreign), "remote", "add", "origin", str(root / "other-origin.git"))
        for key, value in (("user.name", "Branch test"), ("user.email", "branch@example.invalid"),
                           ("commit.gpgsign", "false")):
            _ = fixture.command("-C", str(foreign), "config", key, value)
        _ = fixture.command("-C", str(foreign), "commit", "--allow-empty", "-m", "Other repository")
        _ = fixture.command("-C", str(foreign), "branch", "TEST-foreign-record")
        _ = fixture.command("-C", str(foreign), "branch", "TEST-foreign-owner")
        document = root / "production.md"
        production_id = staff.StaffId(str(uuid5(NAMESPACE_URL, str(document))))
        rows: list[staff.StaffRow] = []
        for name, kind, machine, evidence in (
            ("TEST-merged", "unit", "natedev", "fixed"),
            ("TEST-keep", "unit", "natedev", "fixed"),
            ("TEST-rejected", "unit", "natedev", "fixed"),
            ("TEST-live", "unit", "natedev", "fixed"),
            ("TEST-active<&", "unit", "natedev", "fixed"),
            ("TEST-production", "unit", "natedev", "fixed"),
            ("TEST-unmerged", "unit", "natedev", "fixed"),
            ("TEST-no-unit", "unit", "natedev", "none"),
            ("TEST-foreign-unit", "unit", "mac", "fixed"),
            ("TEST-showrunner-run", "showrunner", "natedev", "fixed"),
            ("TEST-legacy", "unit", "natedev", "legacy"),
            ("TEST-foreign-record", "unit", "natedev", "foreign"),
            ("TEST-foreign-owner", "unit", "natedev", "foreign-fallback"),
            ("TEST-owner-fallback", "unit", "natedev", "owner-fallback"),
            ("TEST-unknown-repository", "unit", "natedev", "unknown"),
            ("TEST-history-only", "unit", "natedev", "history"),
        ):
            _ = fixture.command("checkout", "-b", name, initial)
            _ = fixture.command("commit", "--allow-empty", "-m", f"Commit {name}")
            _ = fixture.command("checkout", "main")
            if name != "TEST-unmerged":
                _ = fixture.command("merge", "--no-ff", name, "-m", f"Merge {name}")
                fixture.merges[name] = fixture.command("rev-parse", "HEAD")
            if evidence == "none":
                continue
            identity = staff.StaffId(str(uuid5(NAMESPACE_URL, str(root / name))))
            tree = (staff.PresentWorktree(machine, fixture.live_worktree) if name == "TEST-live"
                    else staff.PresentWorktree(machine, root / "active") if name == "TEST-active<&"
                    else staff.RemovedWorktree(machine, foreign if evidence == "foreign-fallback"
                                              else repository if evidence in ("foreign", "owner-fallback") else root / "removed" / name))
            row = staff.StaffRow(identity, "showrunner" if kind == "showrunner" else "unit", name,
                                 staff.STAFF_ROOT if kind == "showrunner" else staff.ReportsTo(production_id),
                                 unit_type=staff.NotUnit() if kind == "showrunner" else staff.UnitDetails("direct"),
                                 current_session=identity,
                                 worktree=staff.WorktreeUnfilled() if kind == "showrunner" else tree)
            if evidence != "history":
                rows.append(row)
            event: dict[str, object] = {"event_type": "run_started", "skill": "unit-history", "branch": name,
                                        "working_dir": str(foreign if evidence == "foreign"
                                                           else root / "removed" / name if evidence == "history" else repository),
                                        "run_started_at": 100}
            if evidence in ("foreign-fallback", "owner-fallback", "unknown"):
                del event["working_dir"]
            event["owner_staff_id"] = identity
            if evidence == "legacy":
                event["skill"] = "plan-delegate"
            _ = (history / "runs" / f"{identity}.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
        _ = document.write_text("- **Merge branch:** `TEST-production`\n", encoding="utf-8")
        rows.append(staff.StaffRow(production_id, "showrunner", "production", staff.STAFF_ROOT, current_session=production_id,
                                   doc=staff.LiveDoc("natedev", document)))
        # A producer's launch folder is not a checkout; the listing reads no branch from it.
        producer_id = staff.StaffId(str(uuid5(NAMESPACE_URL, str(root / "producer-folder"))))
        (root / "producer-folder").mkdir()
        rows.append(staff.StaffRow(producer_id, "producer", "TEST-producer", staff.STAFF_ROOT, current_session=producer_id,
                                   worktree=staff.PresentWorktree("natedev", root / "producer-folder")))
        history_document = repository / "docs/plans/former-production.md"
        history_document.parent.mkdir(parents=True)
        _ = history_document.write_text(
            f"- **Repository:** `{repository}`\n\n## Units\n\n"
            + "| Unit | Worktree | Branch |\n| --- | --- | --- |\n"
            + f"| TEST-history-only | `{root / 'removed/TEST-history-only'}` | `TEST-history-only` |\n",
            encoding="utf-8")
        _ = fixture.command("add", "docs/plans/former-production.md")
        _ = fixture.command("commit", "-m", "Retain former unit rows")
        _ = fixture.staff_file.write_text(json.dumps({"schema": 2, "rows": [row.to_json() for row in rows]}), encoding="utf-8")
        _ = fixture.command("worktree", "add", str(fixture.live_worktree), "TEST-live")
        _ = fixture.command("worktree", "add", "-b", "TEST-current<&", str(root / "active"), "main")
        for number in reversed(range(12)):
            name = f"unowned-{number:02}"
            _ = fixture.command("checkout", "-b", name, initial)
            date = f"2000-01-{number + 1:02}T12:00:00+00:00"
            with patch.dict(os.environ, {"GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date}):
                _ = fixture.command("commit", "--allow-empty", "-m", f"Commit {name}")
            _ = fixture.command("checkout", "main")
            _ = fixture.command("merge", "--no-ff", name, "-m", f"Merge {name}")
            fixture.merges[name] = fixture.command("rev-parse", "HEAD")
        _ = fixture.command("push", "origin", "--all")
        with (patch.dict(os.environ, {"STAFF_FILE": str(fixture.staff_file), "UNIT_HISTORY_DIR": str(history),
                                      "REVIEW_LINKS_ROOT": str(root / "reviews"), "REVIEW_LINKS_HOST": "127.0.0.1", "CODEX_THREAD_ID": str(publisher)}),
              patch.object(record_store, "configured_review_vaults", return_value=()),
              patch.object(remote, "local_machine", return_value="natedev")):
            yield fixture


@contextmanager
def branch_receipt_server(root: Path) -> Generator[serve.ReviewLinksServer, None, None]:
    with (patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
          patch.object(change_page, "send_to_staff"),
          started_review_server(("127.0.0.1", 0), root) as server):
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(TEST_HANG_GUARD_SECS)


def post_branch_attempt(server: serve.ReviewLinksServer, path: str, body: str, attempt: str) -> int:
    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=TEST_HANG_GUARD_SECS)
    try:
        connection.request("POST", path, body, {"Content-Type": "application/x-www-form-urlencoded",
                                                "X-Review-Save-Attempt": attempt})
        response = connection.getresponse()
        _ = response.read()
        return response.status
    finally:
        connection.close()


def refuse_branch_deletion(fixture: ScratchBranches) -> Path:
    hook = fixture.origin / "hooks" / "update"
    _ = hook.write_text('#!/bin/sh\ncase "$1" in\n' +
                        'refs/heads/TEST-rejected) echo "Unit removal refused for $1" >&2; exit 1;;\n' +
                        'refs/heads/unowned-00) echo "Unowned removal refused for ${1#refs/heads/}" >&2; exit 1;;\nesac\n',
                        encoding="utf-8")
    hook.chmod(0o755)
    return hook


class BranchPageTests(unittest.TestCase):
    def test_branch_fixture_uses_its_own_state_root(self) -> None:
        with (tempfile.TemporaryDirectory() as inherited,
              patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": inherited}),
              scratch_branches() as fixture):
            self.assertEqual(investigation.state_root(), fixture.root / "state")

    def test_branch_receipt_confirms_all_deleted_after_a_lost_reply(self) -> None:
        with scratch_branches() as fixture:
            page = fixture.page()
            root = page.folder.parent
            path = f"/{page.folder.name}/{branch_page.PAGE_NAME}"
            names = ("TEST-merged", "TEST-legacy")
            body = urlencode({"token": page.token, "branch": names}, doseq=True)
            attempt = uuid4().hex
            key = change_page.native_request_key(path, body, attempt)
            before = fixture.remote_names()

            def lose_reply(handler: serve.ReviewLinksHandler, *_: object, **_fields: object) -> None:
                handler.close_connection = True

            with (branch_receipt_server(root) as server, fail_native_receipt_publication() as attempted,
                  patch.object(serve.ReviewLinksHandler, "branch_response", lose_reply)):
                with self.assertRaises(RemoteDisconnected):
                    _ = post_branch_attempt(server, path, body, attempt)
            self.assertTrue(attempted.is_set())
            self.assertEqual(fixture.remote_names(), before - set(names))

            receipts = change_page.NativePageWrites(root)
            with (patch.object(receipts, "write", side_effect=AssertionError("The receipt read wrote.")),
                  patch.object(change_page, "send_to_staff", side_effect=AssertionError("The receipt read sent.")),
                  patch.object(branch_page, "git", side_effect=AssertionError("The receipt read used Git."))):
                self.assertEqual(branch_page.read_receipt(receipts, branch_page.DELETE_ITEM, key),
                                 {"outcome": "saved", "words_saved": False})
                proof = branch_page.read_deletion(receipts, key)
                assert isinstance(proof, branch_page.BranchDeletionProof)
                self.assertEqual([(fact["name"], fact["result"]) for fact in proof.results],
                                 [(name, "deleted") for name in names])
                other = change_page.native_request_key(path, body + "&branch=TEST-keep", attempt)
                self.assertEqual(branch_page.read_receipt(receipts, branch_page.DELETE_ITEM, other), {"outcome": "missing"})

    def test_branch_receipt_refuses_when_no_branch_is_deleted(self) -> None:
        with scratch_branches() as fixture:
            _ = refuse_branch_deletion(fixture)
            page = fixture.page()
            root = page.folder.parent
            path = f"/{page.folder.name}/{branch_page.PAGE_NAME}"
            body = urlencode({"token": page.token, "branch": "TEST-rejected"})
            attempt = uuid4().hex
            key = change_page.native_request_key(path, body, attempt)
            before = fixture.remote_names()
            with branch_receipt_server(root) as server:
                self.assertEqual(post_branch_attempt(server, path, body, attempt), 200)
                receipt = branch_page.read_receipt(server.native_page_writes, branch_page.DELETE_ITEM, key)
                proof = branch_page.read_deletion(server.native_page_writes, key)
                assert isinstance(proof, branch_page.BranchDeletionProof)
                detail, = proof.kept()
                self.assertIn("Unit removal refused", detail["reason"])
                self.assertEqual(
                    receipt, {"outcome": "refused", "retry": "save",
                              "reason": "0 of 1 branches deleted. TEST-rejected was kept: " +
                                        "Unit removal refused for [branch]"})
                self.assertEqual([fact["name"] for fact in proof.kept()], ["TEST-rejected"])
            self.assertEqual(fixture.remote_names(), before)

    def test_branch_receipt_refuses_a_branch_already_absent_at_origin(self) -> None:
        with scratch_branches() as fixture:
            page = fixture.page()
            name = "TEST-merged"
            _ = fixture.command("push", "origin", "--delete", name)
            path = f"/{page.folder.name}/{branch_page.PAGE_NAME}"
            body = urlencode({"token": page.token, "branch": name})
            attempt = uuid4().hex
            key = change_page.native_request_key(path, body, attempt)
            with branch_receipt_server(page.folder.parent) as server:
                self.assertEqual(post_branch_attempt(server, path, body, attempt), 200)
                self.assertEqual(branch_page.read_receipt(server.native_page_writes, branch_page.DELETE_ITEM, key),
                                 {"outcome": "refused", "retry": "none",
                                  "reason": "0 of 1 branches deleted. TEST-merged was already absent."})

    def test_branch_receipt_counts_only_the_deletion_in_a_mixed_result(self) -> None:
        with scratch_branches() as fixture:
            page = fixture.page()
            _ = fixture.command("push", "origin", "--delete", "TEST-legacy")
            path = f"/{page.folder.name}/{branch_page.PAGE_NAME}"
            body = urlencode({"token": page.token, "branch": ["TEST-merged", "TEST-legacy"]}, doseq=True)
            attempt = uuid4().hex
            key = change_page.native_request_key(path, body, attempt)
            with branch_receipt_server(page.folder.parent) as server:
                self.assertEqual(post_branch_attempt(server, path, body, attempt), 200)
                proof = branch_page.read_deletion(server.native_page_writes, key)
                assert isinstance(proof, branch_page.BranchDeletionProof)
                self.assertEqual([fact["result"] for fact in proof.results], ["deleted", "absent"])
                self.assertEqual(branch_page.read_receipt(server.native_page_writes, branch_page.DELETE_ITEM, key),
                                 {"outcome": "refused", "retry": "none",
                                  "reason": "1 of 2 branches deleted. TEST-legacy was already absent."})

    def test_branch_receipt_keeps_each_result_before_the_next_push(self) -> None:
        with scratch_branches() as fixture:
            page = fixture.page()
            root = page.folder.parent
            path = f"/{page.folder.name}/{branch_page.PAGE_NAME}"
            names = ["TEST-merged", "TEST-legacy"]
            body = urlencode({"token": page.token, "branch": names}, doseq=True)
            attempt = uuid4().hex
            receipts = change_page.NativePageWrites(root)
            key = change_page.native_request_key(path, body, attempt)
            receipt = change_page.NativePageWrite(receipts, key)
            deletion = branch_page.submit(page, body, receipt=receipt, attempt=attempt)
            original = origin_deletion.delete

            def interrupt_after_first(repository: Path, destination: str, ref: str, tip: str
                                      ) -> origin_deletion.Deleted | origin_deletion.Absent | origin_deletion.Kept:
                if ref == "refs/heads/TEST-legacy":
                    raise InterruptedError("The test stops the next push.")
                return original(repository, destination, ref, tip)

            with patch.object(origin_deletion, "delete", side_effect=interrupt_after_first):
                with self.assertRaises(InterruptedError):
                    _ = branch_page.finish_deletion(deletion, receipt=receipt, attempt=attempt)
            receipt.close()
            proof = branch_page.read_deletion(change_page.NativePageWrites(root), key)
            assert isinstance(proof, branch_page.BranchDeletionProof)
            self.assertEqual([fact["result"] for fact in proof.results], ["deleted", "unknown"])
            self.assertNotIn("TEST-merged", fixture.remote_names())
            self.assertIn("TEST-legacy", fixture.remote_names())

    def test_branch_receipt_keeps_first_result_when_later_evidence_writes_fail(self) -> None:
        with scratch_branches() as fixture:
            page = fixture.page()
            path = f"/{page.folder.name}/{branch_page.PAGE_NAME}"
            body = urlencode({"token": page.token, "branch": ["TEST-merged", "TEST-legacy"]}, doseq=True)
            attempt = uuid4().hex
            key = change_page.native_request_key(path, body, attempt)
            write = atomic_file.write_text_atomic
            failed = threading.Event()

            def fail_second(target: Path, content: str, *, new_file_mode: int | None = None) -> None:
                if target.name.endswith(".branches.json") and target.exists():
                    failed.set()
                    raise OSError("The test blocks later branch evidence.")
                write(target, content, new_file_mode=new_file_mode)

            with (branch_receipt_server(page.folder.parent) as server,
                  fail_native_receipt_publication() as publication,
                  patch.object(atomic_file, "write_text_atomic", side_effect=fail_second)):
                self.assertEqual(post_branch_attempt(server, path, body, attempt), 200)
            self.assertTrue(failed.is_set())
            self.assertTrue(publication.is_set())
            receipts = change_page.NativePageWrites(page.folder.parent)
            proof = branch_page.read_deletion(receipts, key)
            assert isinstance(proof, branch_page.BranchDeletionProof)
            self.assertEqual([fact["result"] for fact in proof.results], ["deleted", "unknown"])
            self.assertEqual(branch_page.read_receipt(receipts, branch_page.DELETE_ITEM, key), {"outcome": "unknown"})
            self.assertFalse({"TEST-merged", "TEST-legacy"} & fixture.remote_names())

    def test_branch_receipt_names_only_the_branches_kept_after_a_partial_delete(self) -> None:
        with scratch_branches() as fixture:
            _ = refuse_branch_deletion(fixture)
            page = fixture.page()
            path = f"/{page.folder.name}/{branch_page.PAGE_NAME}"
            body = urlencode({"token": page.token, "branch": ["TEST-merged", "TEST-rejected", "unowned-00"]}, doseq=True)
            attempt = uuid4().hex
            key = change_page.native_request_key(path, body, attempt)
            before = fixture.remote_names()
            with branch_receipt_server(page.folder.parent) as server:
                self.assertEqual(post_branch_attempt(server, path, body, attempt), 200)
                receipt = branch_page.read_receipt(server.native_page_writes, branch_page.DELETE_ITEM, key)
                assert receipt["outcome"] == "refused"
                self.assertEqual(receipt["retry"], "save")
                self.assertTrue(receipt["reason"].startswith("1 of 3 branches deleted."))
                self.assertIn("TEST-rejected was kept:", receipt["reason"])
                self.assertIn("unowned-00 was kept:", receipt["reason"])
                self.assertNotIn("TEST-merged", receipt["reason"])
                proof = branch_page.read_deletion(server.native_page_writes, key)
                assert isinstance(proof, branch_page.BranchDeletionProof)
                unit, unowned = proof.kept()
                self.assertIn("Unit removal refused", unit["reason"])
                self.assertIn("Unowned removal refused", unowned["reason"])
                self.assertNotEqual(unit["reason"], unowned["reason"])
                self.assertEqual(proof.causes(), ("Unit removal refused for [branch]", "Unowned removal refused for [branch]"))
            self.assertEqual(fixture.remote_names(), before - {"TEST-merged"})

    def test_branch_receipt_waits_for_a_replacement_page_before_retry(self) -> None:
        with scratch_branches() as fixture:
            _ = refuse_branch_deletion(fixture)
            page = fixture.page()
            root = page.folder.parent
            path = f"/{page.folder.name}/{branch_page.PAGE_NAME}"
            body = urlencode({"token": page.token, "branch": ["TEST-merged", "TEST-rejected"]}, doseq=True)
            attempt = uuid4().hex
            key = change_page.native_request_key(path, body, attempt)
            publish = branch_page.publish_for
            retries: list[str] = []

            def publish_next(repository: Path, publisher: staff.StaffId) -> branch_page.PublishedBranchPage:
                receipts = change_page.NativePageWrites(root)
                outcome = branch_page.read_receipt(receipts, branch_page.DELETE_ITEM, key)
                if outcome["outcome"] == "refused":
                    retries.append(outcome["retry"])
                return publish(repository, publisher)

            with (branch_receipt_server(root) as server,
                  patch.object(branch_page, "publish_for", side_effect=publish_next)):
                self.assertEqual(post_branch_attempt(server, path, body, attempt), 200)
                outcome = branch_page.read_receipt(server.native_page_writes, branch_page.DELETE_ITEM, key)
            self.assertEqual(retries, ["none"])
            assert outcome["outcome"] == "refused"
            self.assertEqual(outcome["retry"], "save")

    def test_branch_retry_sends_only_kept_branches_with_a_new_attempt(self) -> None:
        with scratch_branches() as fixture:
            hook = refuse_branch_deletion(fixture)
            page = fixture.page()
            root = page.folder.parent
            path = f"/{page.folder.name}/{branch_page.PAGE_NAME}"
            body = urlencode({"token": page.token, "branch": ["TEST-merged", "TEST-rejected", "unowned-00"]}, doseq=True)
            attempt = uuid4().hex
            key = change_page.native_request_key(path, body, attempt)
            before = fixture.remote_names()
            with branch_receipt_server(root) as server:
                self.assertEqual(post_branch_attempt(server, path, body, attempt), 200)
                current = branch_page.page_at(root, path)
                retry = branch_page.retry_form(current, server.native_page_writes, key)
                snapshot = staff.snapshot()
                without_publisher = replace(snapshot, rows=tuple(row for row in snapshot.rows if row.id != page.publisher))
                with patch.object(staff, "snapshot", return_value=without_publisher):
                    self.assertEqual(post_branch_attempt(server, retry.path, retry.body, uuid4().hex), 400)
                    outcome = branch_page.read_receipt(server.native_page_writes, branch_page.DELETE_ITEM, key)
                    assert outcome["outcome"] == "refused"
                    self.assertEqual(outcome["retry"], "none")
                    with self.assertRaisesRegex(ValueError, "no staff record for publisher"):
                        _ = branch_page.retry_form(current, server.native_page_writes, key)
                branch_page.write_manifest(branch_page.without_branches(current, {"TEST-rejected"}))
                try:
                    outcome = branch_page.read_receipt(server.native_page_writes, branch_page.DELETE_ITEM, key)
                    assert outcome["outcome"] == "refused"
                    self.assertEqual(outcome["retry"], "none")
                finally:
                    branch_page.write_manifest(current)
                moved_rows = tuple(replace(row, tip="f" * 40) if row.name == "TEST-rejected" else row for row in current.rows)
                with self.assertRaisesRegex(ValueError, "branch list changed"):
                    _ = branch_page.retry_form(replace(current, rows=moved_rows), server.native_page_writes, key)
                hook.unlink()
                self.assertEqual(post_branch_attempt(server, retry.path, retry.body, attempt), 400)
                wider = retry.body + "&branch=TEST-keep"
                self.assertEqual(post_branch_attempt(server, retry.path, wider, uuid4().hex), 400)
                self.assertEqual(fixture.remote_names(), before - {"TEST-merged"})

                retry_attempt = uuid4().hex
                self.assertEqual(post_branch_attempt(server, retry.path, retry.body, retry_attempt), 200)
                retry_key = change_page.native_request_key(retry.path, retry.body, retry_attempt)
                proof = branch_page.read_deletion(server.native_page_writes, retry_key)
                assert isinstance(proof, branch_page.BranchDeletionProof)
                self.assertEqual([(fact["name"], fact["result"]) for fact in proof.results],
                                 [("TEST-rejected", "deleted"), ("unowned-00", "deleted")])
                self.assertEqual(branch_page.read_receipt(server.native_page_writes, branch_page.DELETE_ITEM, retry_key),
                                 {"outcome": "saved", "words_saved": False})
                self.assertIn("unowned-10", {row.name for row in branch_page.page_at(root, path).rows})
            self.assertEqual(fixture.remote_names(), before - {"TEST-merged", "TEST-rejected", "unowned-00"})

    def test_branch_receipt_does_not_offer_retry_when_retention_is_unconfirmed(self) -> None:
        with scratch_branches() as fixture:
            _ = refuse_branch_deletion(fixture)
            page = fixture.page()
            root = page.folder.parent
            path = f"/{page.folder.name}/{branch_page.PAGE_NAME}"
            body = urlencode({"token": page.token, "branch": ["TEST-merged", "TEST-rejected"]}, doseq=True)
            attempt = uuid4().hex
            key = change_page.native_request_key(path, body, attempt)
            with (branch_receipt_server(root) as server,
                  patch.object(branch_page, "origin_kept_branch", return_value=False)):
                self.assertEqual(post_branch_attempt(server, path, body, attempt), 200)
                proof = branch_page.read_deletion(server.native_page_writes, key)
                assert isinstance(proof, branch_page.BranchDeletionProof)
                self.assertEqual([fact["result"] for fact in proof.results], ["deleted", "unknown"])
                self.assertEqual(branch_page.read_receipt(server.native_page_writes, branch_page.DELETE_ITEM, key),
                                 {"outcome": "unknown"})
                with self.assertRaisesRegex(ValueError, "no confirmed retry"):
                    _ = branch_page.retry_form(branch_page.page_at(root, path), server.native_page_writes, key)

    def test_post_hides_deleted_rows_if_both_saves_fail(self) -> None:
        with (scratch_branches() as fixture,
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1"),
              patch.object(change_page, "send_to_staff")):
            page = fixture.page()
            root = page.folder.parent
            path = f"/{page.folder.name}/{branch_page.PAGE_NAME}"
            branch = "TEST-merged"
            body = urlencode({"token": page.token, "branch": branch})
            headers = {"Content-Type": "application/x-www-form-urlencoded"}
            before = fixture.remote_names()
            with serve.ReviewLinksServer((serve.tailscale_ip(), 0), root) as server:
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                thread.start()
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=TEST_HANG_GUARD_SECS)
                try:
                    with (patch.object(branch_page, "write_manifest", side_effect=OSError("Cannot save the manifest.")),
                          patch.object(branch_page, "publish_for", side_effect=OSError("Cannot publish the next list."))):
                        connection.request("POST", path, body, headers)
                        response = connection.getresponse()
                        content = response.read().decode()
                    self.assertEqual(response.status, 200)
                    self.assertIn('id="branch-failure" role="alert">', content)
                    self.assertIn("The original branch list could not be updated.", content)
                    self.assertIn("The next branch page could not be prepared.", content)
                    offered = BranchForm()
                    offered.feed(content)
                    self.assertNotIn(branch, offered.offered)
                    self.assertIn("TEST-keep", offered.offered)
                    self.assertEqual(fixture.remote_names(), before - {branch})
                    self.assertIn(branch, [row.name for row in branch_page.page_at(root, path).rows])
                finally:
                    connection.close()
                    server.shutdown()
                    thread.join(TEST_HANG_GUARD_SECS)

    def test_unit_names_have_role_colors_and_unknown_names_stay_plain(self) -> None:
        member = staff.StaffRow(staff.StaffId("role-test"), "unit", "Builder", staff.StaffRoot(), current_session=staff.StaffId("role-test"))
        row = branch_page.MergedUnitBranch("merged", member.name, "abc", "2026-11-16T12:00:00+00:00",
            "def", "2026-11-16T13:00:00+00:00", branch_page.InactiveUnit())
        page = branch_page.BranchPage(Path(), (row, replace(row, unit="nate")), "private", member.id, Path())
        with (patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((member,))),
              patch.object(accounts, "role_colors", return_value={"role.unit-director": "#ffaf02"})):
            body = branch_page.render(page).decode()
        self.assertEqual(body.count(page_frame.BUTTON_STATES), 1)
        self.assertRegex(body, r'data-color-text="role.unit-director"[^>]*>Builder</span>')
        prefix = '<span class="staff-name" data-color-text="role.unit-director" style="color:#ffaf02">Unit:</span>'
        self.assertEqual(body.count(prefix), 2)
        self.assertIn(prefix + ' nate — not active', body)

    def test_lists_only_merged_recorded_natedev_unit_branches_and_checks_each_row(self) -> None:
        for live_directory in ("present", "missing", "pruned", "newest-run", "unrecorded", "remote-main", "enrolled"):
            with self.subTest(live_directory=live_directory), scratch_branches() as fixture:
                if live_directory in ("missing", "pruned", "newest-run", "unrecorded"):
                    shutil.rmtree(fixture.live_worktree)
                if live_directory in ("pruned", "newest-run", "unrecorded"):
                    _ = fixture.command("worktree", "prune", "--expire=now")
                if live_directory == "unrecorded":
                    live = next(row for row in staff.snapshot().rows if row.name == "TEST-live")
                    (fixture.history / "runs" / f"{live.id}.jsonl").unlink()
                    with self.assertRaisesRegex(ValueError, "TEST-live: cannot read the active branch:"):
                        _ = fixture.rows()
                    continue
                if live_directory == "newest-run":
                    live = next(row for row in staff.snapshot().rows if row.name == "TEST-live")
                    old: dict[str, object] = {"event_type": "run_started", "skill": "unit-history", "branch": "TEST-keep",
                                              "owner_staff_id": live.id, "working_dir": str(fixture.repository),
                                              "run_started_at": 1}
                    _ = (fixture.history / "runs/zzz-old.jsonl").write_text(json.dumps(old) + "\n", encoding="utf-8")
                if live_directory == "remote-main":
                    clone = fixture.root / "second-clone"
                    _ = fixture.command("clone", "--branch", "main", str(fixture.origin), str(clone))
                    for key, value in (("user.name", "Branch test"), ("user.email", "branch@example.invalid"),
                                       ("commit.gpgsign", "false")):
                        _ = fixture.command("-C", str(clone), "config", key, value)
                    _ = fixture.command("-C", str(clone), "checkout", "TEST-merged")
                    _ = fixture.command("-C", str(clone), "commit", "--allow-empty", "-m", "New branch commit")
                    _ = fixture.command("-C", str(clone), "checkout", "main")
                    _ = fixture.command("-C", str(clone), "merge", "--no-ff", "TEST-merged", "-m", "Merge new branch commit")
                    fixture.merges["TEST-merged"] = fixture.command("-C", str(clone), "rev-parse", "HEAD")
                    _ = fixture.command("-C", str(clone), "push", "origin", "main", "TEST-merged")
                if live_directory == "enrolled":
                    integration = fixture.root / "integration"
                    _ = fixture.command("worktree", "add", str(integration), "TEST-production")
                    pointer = fixture.repository / "docs/plans/former-production.md"
                    live_doc = pointer.with_name("former-production-live.md")
                    unit_table = pointer.read_text(encoding="utf-8").split("## Units", 1)[1]
                    _ = live_doc.write_text(
                        f"- **Repository:** `{fixture.repository}`\n- **Merge branch:** `TEST-production`\n"
                        + f"- **Merge checkout:** `{fixture.repository}`\n- **Showrunner checkout:** `{integration}`\n"
                        + f"- **Log:** `production.log`\n\n## Units{unit_table}", encoding="utf-8")
                    _ = pointer.write_text(f"Moved to staff {fixture.publisher}.\n", encoding="utf-8")
                    _ = fixture.command("commit", "-am", "Point to the live production")
                    _ = fixture.command("push", "origin", "main")
                    rows = [replace(row, doc=staff.LiveDoc("natedev", live_doc)) if row.id == fixture.publisher else row
                            for row in staff.snapshot().rows]
                    _ = fixture.staff_file.write_text(json.dumps({"schema": 2, "rows": [row.to_json() for row in rows]}),
                                                      encoding="utf-8")
                    self.assertIn("TEST-production", fixture.remote_names())
                    self.assertNotIn("TEST-production", {row.name for row in fixture.listing().rows})
                rows = fixture.rows()
                expected = {"TEST-merged", "TEST-keep", "TEST-rejected", "TEST-legacy", "TEST-owner-fallback",
                            "TEST-history-only", "TEST-active<&"}
                self.assertEqual({row.name for row in rows}, expected)
                page = branch_page.BranchPage(fixture.repository, rows, "test-token", fixture.publisher, fixture.root)
                form = BranchForm()
                content = branch_page.render(page).decode("utf-8")
                form.feed(content)
                content_text = re.sub(r"<[^>]*>", "", content)
                self.assertEqual(set(form.checked), expected)
                for row in rows:
                    source = f"origin/{row.name}" if live_directory == "remote-main" else row.name
                    self.assertEqual(row.unit, row.name)
                    self.assertEqual(row.tip, fixture.command("rev-parse", source))
                    self.assertEqual(row.merge, fixture.merges[row.name])
                    self.assertEqual(row.commit_date, fixture.command("show", "-s", "--format=%cI", source))
                    self.assertEqual(row.merge_date, fixture.command("show", "-s", "--format=%cI", row.merge))
                    self.assertIn(row.merge[:12], content)
                    self.assertIn(row.merge_date, content_text)
                    if row.name == "TEST-active<&":
                        current_branch = fixture.command("-C", str(fixture.root / "active"), "branch", "--show-current")
                        self.assertNotEqual(row.name, current_branch)
                        self.assertEqual(row.unit_status, branch_page.ActiveUnitBranch(current_branch))
                        self.assertIn(f"Unit: {html.escape(row.unit)} — active, now on branch {html.escape(current_branch)}", content_text)
                    else:
                        self.assertEqual(row.unit_status, branch_page.InactiveUnit())
                        self.assertIn(f"Unit: {html.escape(row.unit)} — not active", content_text)
                listing = fixture.listing()
                unowned = [row for row in listing.rows if isinstance(row, branch_page.MergedUnownedBranch)]
                expected_unowned = [f"unowned-{number:02}" for number in range(10)]
                self.assertEqual([row.name for row in unowned], expected_unowned)
                eligible = fixture.remote_names() - expected - {"main", "TEST-production", "TEST-live",
                                                               "TEST-current<&", "TEST-unmerged"}
                self.assertEqual(listing.unowned_total, len(eligible))
                all_rows = BranchForm()
                full_content = branch_page.render(fixture.page()).decode("utf-8")
                all_rows.feed(full_content)
                full_content_text = re.sub(r"<[^>]*>", "", full_content)
                self.assertEqual(all_rows.checked, [row.name for row in listing.rows])
                self.assertIn(f"Merged, no owner recorded (10 of {len(eligible)})", full_content)
                self.assertNotIn("TEST-production", all_rows.offered)
                self.assertNotIn("TEST-live", all_rows.offered)
                self.assertNotIn("TEST-current<&", all_rows.offered)
                for row in unowned:
                    self.assertEqual(row.commit_date, fixture.command("show", "-s", "--format=%cI", row.name))
                    self.assertEqual(row.merge, fixture.merges[row.name])
                    self.assertIn(row.commit_date, full_content_text)
                    self.assertIn(row.merge[:12], full_content)
                    self.assertIn(row.merge_date, full_content_text)
                for date_row in (rows[0], unowned[0]):
                    for commit_date, merge_date, commit_markup, merge_markup in (
                        ("2026-11-11T12:00:00+00:00", "2026-11-11T12:00:00+00:00",
                         '<strong class="date-in-order">2026-11-11</strong>T12:00:00+00:00',
                         '<strong class="date-in-order">2026-11-11</strong>T12:00:00+00:00'),
                        ("2026-11-11T14:00:00+03:00", "2026-11-11T12:00:00+00:00",
                         '<strong class="date-in-order">2026-11-11</strong>T14:00:00+03:00',
                         '<strong class="date-in-order">2026-11-11</strong>T12:00:00+00:00'),
                        ("2026-11-11T11:30:00-02:00", "2026-11-11T12:00:00+00:00",
                         '<strong class="date-out-of-order">2026-11-11</strong>T11:30:00-02:00',
                         '<strong class="date-out-of-order">2026-11-11</strong>T12:00:00+00:00'),
                    ):
                        with self.subTest(section=date_row.section, commit_date=commit_date, merge_date=merge_date):
                            dated_row = replace(date_row, commit_date=commit_date, merge_date=merge_date)
                            dated_page = branch_page.BranchPage(fixture.repository, (dated_row,), "test-token", fixture.publisher, fixture.root,
                                                               int(isinstance(dated_row, branch_page.MergedUnownedBranch)))
                            dated_content = branch_page.render(dated_page).decode("utf-8")
                            self.assertIn(f'Last commit: {commit_markup}', dated_content)
                            self.assertIn(f'Merged into main: {dated_row.merge[:12]} · {merge_markup}', dated_content)

    def test_delete_reports_each_result_and_keeps_unchecked_branches(self) -> None:
        for state in ("unchanged", "advanced", "registered after page"):
            with self.subTest(state=state), scratch_branches() as fixture:
                hook = fixture.origin / "hooks" / "update"
                _ = hook.write_text('#!/bin/sh\nif [ "$1" = refs/heads/TEST-rejected ]; then\n'
                                    + '  echo "TEST deletion refused" >&2\n  exit 1\nfi\n', encoding="utf-8")
                hook.chmod(0o755)
                page = branch_page.BranchPage(fixture.repository, fixture.rows(), "test-token", fixture.publisher, fixture.root)
                if state == "advanced":
                    _ = fixture.command("checkout", "TEST-merged")
                    _ = fixture.command("commit", "--allow-empty", "-m", "New work after publication")
                    _ = fixture.command("push", "origin", "TEST-merged")
                if state == "registered after page":
                    document = fixture.root / "late-production.md"
                    _ = document.write_text("- **Merge branch:** TEST-merged\n")
                    _ = fixture_member("showrunner", name="late-production",
                                       doc=staff.LiveDoc(remote.local_machine(), document))
                before = fixture.remote_names()
                deletion = branch_page.submit(page, urlencode({"token": page.token,
                                                              "branch": ["TEST-rejected", "TEST-merged", "TEST-legacy"]}, doseq=True))
                results = branch_page.delete_selected(deletion)
                self.assertEqual([result.name for result in results], ["TEST-rejected", "TEST-merged", "TEST-legacy"])
                self.assertIn("TEST deletion refused", results[0].message)
                if state == "advanced":
                    self.assertIn("branch moved", results[1].message)
                elif state == "registered after page":
                    self.assertIn("production merge branch", results[1].message)
                else:
                    self.assertEqual(results[1].message, "deleted")
                self.assertEqual(results[2].message, "deleted")
                removed = {"TEST-merged", "TEST-legacy"} if state == "unchanged" else {"TEST-legacy"}
                self.assertEqual(fixture.remote_names(), before - removed)
                no_owner_page = fixture.page()
                no_owner_rows = [row.name for row in no_owner_page.rows
                                 if isinstance(row, branch_page.MergedUnownedBranch)]
                expected_kept: set[str] = set()
                for selection in (no_owner_rows[::2], []):
                    with self.subTest(selection=selection):
                        before_unowned = fixture.remote_names()
                        kept = set(no_owner_rows) - set(selection)
                        deletion = branch_page.submit(no_owner_page, urlencode(
                            {"token": no_owner_page.token, "branch": selection}, doseq=True))
                        no_owner_results = branch_page.delete_selected(deletion)
                        self.assertEqual([result.name for result in no_owner_results], selection)
                        self.assertEqual(fixture.remote_names(), before_unowned - set(selection))
                        expected_kept.update(kept)
                        saved = cast(list[str], json.loads(
                            (fixture.root / "reviews" / branch_page.KEPT).read_text(encoding="utf-8")))
                        self.assertEqual(set(saved), expected_kept)
                        self.assertTrue(kept <= fixture.remote_names())
                        next_page = fixture.page()
                        self.assertTrue(set(no_owner_rows).isdisjoint(row.name for row in next_page.rows))
                        remaining_unowned = [row for row in next_page.rows
                                            if isinstance(row, branch_page.MergedUnownedBranch)]
                        self.assertEqual(next_page.unowned_total, no_owner_page.unowned_total - len(no_owner_rows))
                        expected_next = ["unowned-10", "unowned-11"] if selection else []
                        self.assertEqual([row.name for row in remaining_unowned[:2]], expected_next)
                        no_owner_page = next_page
                        no_owner_rows = [row.name for row in remaining_unowned]

    def test_invalid_or_stale_selections_preserve_remote_branches(self) -> None:
        for change in ("unlisted", "token"):
            with self.subTest(change=change), scratch_branches() as fixture:
                page = branch_page.BranchPage(fixture.repository, fixture.rows(), "test-token", fixture.publisher, fixture.root)
                token, selected = page.token, "TEST-merged"
                if change == "unlisted":
                    selected = "TEST-no-unit"
                else:
                    token = "wrong-token"
                before = fixture.command("ls-remote", "--heads", "origin")
                body = urlencode({"token": token, "branch": [selected, "TEST-keep"]}, doseq=True)
                with self.assertRaises(ValueError):
                    _ = branch_page.submit(page, body)
                self.assertEqual(fixture.command("ls-remote", "--heads", "origin"), before)
                url = branch_page.publish(fixture.repository)
                root = fixture.root / "reviews"
                path = urlsplit(url).path
                manifest_path = root / path.split("/")[1] / branch_page.MANIFEST
                original = manifest_path.read_text(encoding="utf-8")
                for defect in ("old form", "unknown section", "extra row field", "invalid count", "missing publisher"):
                    with self.subTest(defect=defect):
                        manifest = cast(dict[str, object], json.loads(original))
                        manifest_rows = cast(list[dict[str, object]], manifest["rows"])
                        if defect == "old form":
                            del manifest["unowned_total"]
                            for row in manifest_rows:
                                del row["section"]
                        elif defect == "unknown section":
                            manifest_rows[0]["section"] = "other"
                        elif defect == "extra row field":
                            manifest_rows[-1]["unit"] = "invented"
                        elif defect == "invalid count":
                            manifest["unowned_total"] = 0
                        else:
                            del manifest["publisher"]
                        _ = manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                        with self.assertRaises(ValueError):
                            _ = branch_page.page_at(root, path)
                        if defect in ("unknown section", "extra row field"):
                            listing = branch_page.page_at(root, path, allow_unavailable_rows=True)
                            position = 1 if defect == "unknown section" else len(manifest_rows)
                            self.assertEqual([row.position for row in listing.unavailable], [position])
                            self.assertEqual(len(listing.rows), len(manifest_rows) - 1)
                with patch.dict(os.environ, {"CODEX_THREAD_ID": str(uuid5(NAMESPACE_URL, "unrecorded publisher"))}):
                    with self.assertRaisesRegex(ValueError, "the current session has no staff row"):
                        _ = branch_page.publish(fixture.repository)

    def test_damaged_branch_row_keeps_the_listing_and_blocks_deletion(self) -> None:
        with (scratch_branches() as fixture,
              patch.object(serve, "tailscale_ip", return_value="127.0.0.1")):
            page = fixture.page()
            path = f"/{page.folder.name}/{branch_page.PAGE_NAME}"
            manifest_path = page.folder / branch_page.MANIFEST
            manifest = cast(dict[str, object], json.loads(manifest_path.read_text(encoding="utf-8")))
            rows = cast(list[dict[str, object]], manifest["rows"])
            damaged_branch = rows[-1]["name"]
            rows[-1]["section"] = "invalid"
            damaged_manifest = json.dumps(manifest)
            _ = manifest_path.write_text(damaged_manifest, encoding="utf-8")
            before = fixture.remote_names()
            with started_review_server(("127.0.0.1", 0), page.folder.parent) as server:
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                thread.start()
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=TEST_HANG_GUARD_SECS)
                try:
                    connection.request("GET", path)
                    response = connection.getresponse()
                    content = response.read().decode()
                    self.assertEqual(response.status, 200)
                    form = BranchForm()
                    form.feed(content)
                    self.assertIn("TEST-merged", form.offered)
                    self.assertNotIn(damaged_branch, form.offered)
                    self.assertIn(f"Unavailable branch rows in {branch_page.MANIFEST} · {len(rows)}.", content)
                    self.assertIn('<a href="">Retry</a>', content)
                    self.assertIn("<button disabled>Delete</button>", content)
                    connection.request("POST", path, urlencode({"token": form.token, "branch": "TEST-merged"}),
                                       {"Content-Type": "application/x-www-form-urlencoded"})
                    response = connection.getresponse()
                    _ = response.read()
                    self.assertIn(response.status, (400, 404))
                finally:
                    connection.close()
                    server.shutdown()
                    thread.join(TEST_HANG_GUARD_SECS)
            self.assertEqual(fixture.remote_names(), before)
            self.assertEqual(manifest_path.read_text(encoding="utf-8"), damaged_manifest)
            self.assertFalse((page.folder.parent / branch_page.KEPT).exists())

    def test_published_page_serves_checked_rows_and_deletes_through_the_form(self) -> None:
        with scratch_branches() as fixture:
            hook = fixture.origin / "hooks" / "update"
            gate = fixture.root / "delete.lock"
            _ = hook.write_text('#!/usr/bin/env python3\nimport fcntl\nimport sys\nfrom pathlib import Path\n'
                                + 'if sys.argv[1] == "refs/heads/TEST-rejected":\n'
                                + '    print("TEST deletion refused", file=sys.stderr)\n    raise SystemExit(1)\n'
                                + 'if sys.argv[1] == "refs/heads/TEST-merged":\n'
                                + f'    with Path({str(gate)!r}).open("a") as lock:\n'
                                + '        fcntl.flock(lock, fcntl.LOCK_EX)\n', encoding="utf-8")
            hook.chmod(0o755)
            rows = fixture.listing().rows
            url = branch_page.publish(fixture.repository)
            root = fixture.root / "reviews"
            page = branch_page.page_at(root, urlsplit(url).path)
            self.assertEqual(page.rows, rows)
            self.assertEqual(page.publisher, fixture.publisher)
            messages: Queue[tuple[staff.StaffId, str, str]] = Queue()
            sent: list[tuple[staff.StaffId, str, str]] = []
            completed: Queue[Path] = Queue()
            started: Queue[Path] = Queue()
            fail_send = False

            def receive(identity: staff.StaffId, sender: str, message: str) -> None:
                nonlocal fail_send
                if fail_send:
                    fail_send = False
                    raise RuntimeError("TEST result send failed")
                sent.append((identity, sender, message))
                messages.put((identity, sender, message))

            delete_branches = serve.ReviewLinksHandler.delete_branches

            def finish_request(handler: serve.ReviewLinksHandler) -> None:
                current_page = branch_page.page_at(root, handler.path)
                try:
                    delete_branches(handler)
                finally:
                    completed.put(current_page.folder)

            delete_selected = branch_page.delete_selected

            def start_deletion(deletion: branch_page.BranchDeletion) -> tuple[branch_page.DeleteResult, ...]:
                started.put(deletion.page.folder)
                return delete_selected(deletion)

            _ = self.enterContext(patch.object(serve.ReviewLinksHandler, "delete_branches", new=finish_request))
            deletions = self.enterContext(patch.object(branch_page, "delete_selected", side_effect=start_deletion))
            _ = self.enterContext(patch.object(change_page, "send_to_staff", side_effect=receive))
            _ = self.enterContext(patch.object(serve, "tailscale_ip", return_value="127.0.0.1"))
            address = serve.tailscale_ip()
            with started_review_server((address, 0), root) as server:
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                thread.start()
                try:
                    connection = HTTPConnection(address, server.server_port, timeout=TEST_HANG_GUARD_SECS)
                    self.addCleanup(connection.close)
                    path = urlsplit(url).path
                    connection.request("GET", path)
                    response = connection.getresponse()
                    content = response.read().decode("utf-8")
                    self.assertEqual(response.status, 200)
                    form = BranchForm()
                    form.feed(content)
                    self.assertIn("TEST-merged", form.checked)
                    no_owner_rows = [row.name for row in page.rows if isinstance(row, branch_page.MergedUnownedBranch)]
                    kept_branch = no_owner_rows[0]
                    selected = ["TEST-merged", "TEST-rejected", *no_owner_rows[1:]]
                    body = urlencode({"token": form.token, "branch": selected}, doseq=True)
                    before = fixture.remote_names()
                    connection.request("POST", path, urlencode({"token": "bad"}),
                                       {"Content-Type": "application/x-www-form-urlencoded"})
                    response = connection.getresponse()
                    self.assertEqual(response.status, 400)
                    self.assertIn(b'id="branch-failure" role="alert">invalid branch form token</p>', response.read())
                    self.assertEqual(completed.get(timeout=TEST_HANG_GUARD_SECS), page.folder)
                    self.assertEqual(fixture.remote_names(), before)
                    with file_lock.exclusive(gate):
                        connection.request("POST", path, body, {"Content-Type": "application/x-www-form-urlencoded"})
                        self.assertEqual(started.get(timeout=TEST_HANG_GUARD_SECS), page.folder)
                        self.assertEqual(fixture.remote_names(), before)
                        saved_kept = cast(list[str], json.loads((root / branch_page.KEPT).read_text(encoding="utf-8")))
                        self.assertIn(kept_branch, saved_kept)
                        self.assertFalse((page.folder / branch_page.USED).exists())
                        concurrent = HTTPConnection(address, server.server_port, timeout=TEST_HANG_GUARD_SECS)
                        self.addCleanup(concurrent.close)
                        concurrent.request("GET", path)
                        response = concurrent.getresponse()
                        self.assertEqual(response.status, 200)
                        self.assertIn(b'value="TEST-merged"', response.read())
                        concurrent.request("POST", path, body, {"Content-Type": "application/x-www-form-urlencoded"})
                        response = concurrent.getresponse()
                        self.assertEqual(response.status, 409)
                        self.assertIn(b'A branch deletion is already in progress.', response.read())
                        self.assertEqual(completed.get(timeout=TEST_HANG_GUARD_SECS), page.folder)
                        self.assertEqual(fixture.remote_names(), before)
                        self.assertEqual(deletions.call_count, 1)
                        stamps = dict(server.module_stamps)
                        with patch.object(serve, "loaded_module_stamps",
                                          return_value={Path(serve.__file__): serve.ModuleStampUnavailable.UNREADABLE}):
                            server.next_code_check = 0
                            serve.ReviewLinksServer.service_actions(server)
                        self.assertEqual(server.module_stamps, stamps)
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    result = response.read().decode("utf-8")
                    self.assertIn('id="branch-failure" role="alert">TEST-rejected:', result)
                    self.assertIn("TEST deletion refused", result)
                    remaining = BranchForm()
                    remaining.feed(result)
                    self.assertNotIn("TEST-merged", remaining.offered)
                    self.assertIn("TEST-rejected", remaining.offered)
                    identity, sender, message = messages.get(timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(completed.get(timeout=TEST_HANG_GUARD_SECS), page.folder)
                    self.assertTrue((page.folder / branch_page.USED).exists())
                    with server.branch_deletions_lock:
                        self.assertFalse(server.branch_deletions)
                    self.assertEqual(identity, fixture.publisher)
                    self.assertEqual(sender, change_page.SENDER)
                    self.assertIn("TEST deletion refused", message)
                    self.assertIn("TEST-merged: deleted", message)
                    for name in selected:
                        if name != "TEST-rejected":
                            self.assertIn(f"{name}: deleted", message)
                    self.assertEqual(fixture.remote_names(), before - (set(selected) - {"TEST-rejected"}))
                    next_link = re.search(r"Next page: (\S+) \((\d+) of (\d+) no-owner branches\)", message)
                    if next_link is None:
                        self.fail(message)
                    next_path = urlsplit(next_link[1]).path
                    self.assertIn(f'action="{next_path}"', result)
                    next_page = branch_page.page_at(root, next_path)
                    self.assertEqual(remaining.token, next_page.token)
                    self.assertEqual(next_page.publisher, fixture.publisher)
                    self.assertEqual(int(next_link[2]), sum(isinstance(row, branch_page.MergedUnownedBranch)
                                                           for row in next_page.rows))
                    self.assertEqual(int(next_link[3]), page.unowned_total - len(no_owner_rows))
                    connection.request("GET", next_path)
                    response = connection.getresponse()
                    content = response.read().decode("utf-8")
                    self.assertEqual(response.status, 200)
                    self.assertNotIn("No branches are available to delete.", content)
                    retry = BranchForm()
                    retry.feed(content)
                    self.assertIn("TEST-rejected", retry.offered)
                    self.assertIn("TEST-rejected", retry.checked)
                    self.assertIn("TEST-keep", retry.offered)
                    self.assertNotIn("TEST-merged", retry.offered)
                    self.assertNotIn(kept_branch, retry.offered)
                    self.assertIn("unowned-10", retry.offered)
                    self.assertIn("unowned-11", retry.offered)
                    before_reuse = fixture.remote_names()
                    for method, expected_status in (("GET", 200), ("POST", 400)):
                        with self.subTest(method=method):
                            connection.request(method, path, body if method == "POST" else None,
                                               {"Content-Type": "application/x-www-form-urlencoded"})
                            response = connection.getresponse()
                            content = response.read().decode("utf-8")
                            self.assertEqual(response.status, expected_status)
                            reopened = BranchForm()
                            reopened.feed(content)
                            self.assertEqual(reopened.offered, remaining.offered)
                            self.assertEqual(reopened.token, remaining.token)
                            self.assertIn(f'action="{next_path}"', content)
                            if method == "POST":
                                self.assertEqual(completed.get(timeout=TEST_HANG_GUARD_SECS), next_page.folder)
                                self.assertIn("invalid branch form token", content)
                            self.assertEqual(fixture.remote_names(), before_reuse)
                            self.assertEqual(len(sent), 1)
                    self.assertIn(kept_branch, fixture.remote_names())
                    fail_send = True
                    retry_body = urlencode({"token": retry.token, "branch": ["TEST-rejected", "unowned-10"]},
                                           doseq=True)
                    connection.request("POST", next_path, retry_body,
                                       {"Content-Type": "application/x-www-form-urlencoded"})
                    response = connection.getresponse()
                    content = response.read().decode("utf-8")
                    self.assertEqual(response.status, 200)
                    self.assertIn("The branch results could not be sent.", content)
                    self.assertIn("TEST deletion refused", content)
                    after_failure = BranchForm()
                    after_failure.feed(content)
                    self.assertIn("TEST-rejected", after_failure.offered)
                    self.assertNotIn("unowned-10", after_failure.offered)
                    self.assertEqual(completed.get(timeout=TEST_HANG_GUARD_SECS), next_page.folder)
                    self.assertTrue((next_page.folder / branch_page.USED).exists())
                    self.assertFalse(fail_send)
                    self.assertEqual(len(sent), 1)
                    self.assertEqual(fixture.remote_names(), before - (set(selected) - {"TEST-rejected"}) - {"unowned-10"})
                    retry_link = re.search(r'<form method="post" action="([^"]+)"', content)
                    assert retry_link is not None
                    retry_path = retry_link[1]
                    connection.request("GET", next_path)
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    reopened = BranchForm()
                    reopened.feed(response.read().decode("utf-8"))
                    self.assertEqual(reopened.offered, after_failure.offered)
                    self.assertEqual(reopened.token, after_failure.token)
                    self.assertEqual(branch_page.page_at(root, path).folder, root / retry_path.split("/")[1])
                    hook.unlink()
                    connection.request("POST", retry_path, urlencode({"token": after_failure.token,
                                                                    "branch": ["TEST-rejected"]}, doseq=True),
                                       {"Content-Type": "application/x-www-form-urlencoded"})
                    response = connection.getresponse()
                    content = response.read().decode("utf-8")
                    self.assertEqual(response.status, 200)
                    self.assertIn('id="branch-failure" role="alert" hidden></p>', content)
                    self.assertNotIn('value="TEST-rejected"', content)
                    identity, sender, message = messages.get(timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(completed.get(timeout=TEST_HANG_GUARD_SECS), root / retry_path.split("/")[1])
                    self.assertIn("TEST-rejected: deleted", message)
                    self.assertEqual(fixture.remote_names(), before - set(selected) - {"unowned-10"})
                    final_link = re.search(r"Next page: (\S+)", message)
                    if final_link is None:
                        self.fail(message)
                    final_path = urlsplit(final_link[1]).path
                    final_page = branch_page.page_at(root, final_path)
                    final_selection = [row.name for row in final_page.rows]
                    final_body = urlencode({"token": final_page.token, "branch": final_selection}, doseq=True)
                    headers = {"Content-Type": "application/x-www-form-urlencoded"}

                    connection.request("POST", final_path, final_body, headers)
                    response = connection.getresponse()
                    content = response.read().decode("utf-8")
                    self.assertEqual(response.status, 200)
                    self.assertIn("No branches are available to delete.", content)
                    self.assertIn('id="branch-failure" role="alert" hidden></p>', content)
                    identity, sender, message = messages.get(timeout=TEST_HANG_GUARD_SECS)
                    self.assertEqual(completed.get(timeout=TEST_HANG_GUARD_SECS), final_page.folder)
                    self.assertIn("No branches remain to delete.", message)
                    self.assertEqual(branch_page.page_at(root, path).rows, ())
                    self.assertEqual(fixture.remote_names(), before - set(selected) - {"unowned-10"} - set(final_selection))
                    connection.request("GET", f"/{path.split('/')[1]}/{branch_page.MANIFEST}")
                    response = connection.getresponse()
                    _ = response.read()
                    self.assertEqual(response.status, 404)
                finally:
                    server.shutdown()
                    thread.join(TEST_HANG_GUARD_SECS)


if __name__ == "__main__":
    _ = unittest.main()

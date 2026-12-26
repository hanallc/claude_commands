"""Check tip records and branch changes with a private origin."""
from __future__ import annotations

import fcntl
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from typing import cast, override
from unittest import mock

from scripts.build_queue import admission_client, admission_records
from scripts.agents import remote
from scripts.build_queue.queue_fixture import head_reading, queue_read_fixture
from scripts.lib import build_copies, build_folders
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lint.memory_test_support import admission_policy_fixture, write_config_fixture
from scripts.message import send_budget, session_send
from scripts.production import duty_alert, land_queue, land_runs, merge_checkpoint, producer_map, retired_units, staff
from scripts.production.production_names import MERGE_CHECKOUT_FIELD
from scripts.worktree import tips, worktree_records, worktrees


class TipTests(unittest.TestCase):
    root: Path = Path()
    origin: Path = Path()
    checkout: Path = Path()
    ledger_root: Path = Path()
    first: str = ""
    second: str = ""

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.origin = self.root / "sample.git"
        self.checkout = self.root / "checkout"
        self.ledger_root = self.root / "tips"
        identity = staff.StaffId("01876a32-0000-7000-8000-000000000001")
        other = staff.StaffId("01876a32-0000-7000-8000-000000000002")
        members = staff.StaffSnapshot((
            staff.StaffRow(identity, "unit", "example", staff.StaffRoot(), current_session=identity),
            staff.StaffRow(other, "unit", "other", staff.StaffRoot(), current_session=other),
        ))
        environment = fixture_git_environment(self.root)
        environment.update({
            "HOME": str(self.root), "CONF_DIR": str(self.root), "GATE_STATE_DIR": str(self.root / "gate"),
            "CODEX_THREAD_ID": str(identity), "WORKTREES_STATE_DIR": str(self.root / "worktree-records"),
        })
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, environment, clear=True)))
        _ = self.enterContext(mock.patch.object(staff, "local_snapshot", return_value=members))
        _ = self.enterContext(mock.patch.object(staff, "authority_snapshot", return_value=members))
        empty = queue_read_fixture(admission_records.QueueView((), (), 1, 0, 0, 1), admission_policy_fixture())
        _ = self.enterContext(mock.patch.object(admission_client, "view", return_value=empty))
        _ = write_config_fixture(self.root / "build_folders.conf",
                                 f"roots.build={self.root / 'build'}\nroots.build.natedev={self.root / 'build'}\n"
                                 + f"roots.build.mac={self.root / 'build'}\nroots.workspace={self.root / 'trees'}\n")
        _ = write_config_fixture(self.root / "copies.conf")
        _ = write_config_fixture(self.root / "machines.conf")
        _ = write_config_fixture(self.root / "user_zone.conf", "zone=UTC\n")
        self.write_tip_config(30)
        _ = self.git(self.root, "init", "--bare", "-q", str(self.origin))
        _ = self.git(self.root, "init", "-q", "-b", "main", str(self.checkout))
        _ = self.git(self.checkout, "remote", "add", "origin", str(self.origin))
        self.first = commit_repository(self.checkout, "first", allow_empty=True)
        self.second = commit_repository(self.checkout, "second", allow_empty=True)
        _ = self.git(self.checkout, "push", "origin", "main")

    def write_tip_config(self, days: int) -> None:
        _ = (self.root / "branch_tips.conf").write_text(
            f"root={self.ledger_root}\n# whole: 1..\ndeleted_days={days}\n", encoding="utf-8")

    def git(self, path: Path, *args: str) -> str:
        return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True,
                              check=True, timeout=15).stdout.strip()

    def branches(self) -> Mapping[str, str]:
        contents = self.git(self.origin, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads")
        return {name: sha for line in contents.splitlines() for name, sha in (line.split(),)}

    def command(self, *args: str) -> tuple[int, str, str]:
        with chdir(self.checkout), redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            status = tips.main(args)
        return status, stdout.getvalue(), stderr.getvalue()

    def push(self, item: str, commit: str, *scope: str) -> str:
        status, output, error = self.command("push", "--item", item, *scope, commit)
        self.assertEqual((status, error), (0, ""))
        return output

    def ledger_path(self) -> Path:
        path, = self.ledger_root.glob("*.jsonl")
        return path

    def rows(self) -> dict[str, dict[str, object]]:
        records = [cast(dict[str, object], json.loads(line)) for line in self.ledger_path().read_text().splitlines()]
        return {str(row["branch"]): row for row in records}

    def register_production(self, integration: Path, *, ancestor: bool = True) -> None:
        document = self.checkout / "sample-production.md"
        _ = document.write_text(f"- **{MERGE_CHECKOUT_FIELD}:** `{integration}`\n")
        members = staff.authority_snapshot()
        owner = tips.caller_unit()
        showrunner_id = staff.StaffId("01876a32-0000-7000-8000-000000000003")
        showrunner = staff.StaffRow(showrunner_id, "showrunner", "sample", staff.StaffRoot(),
                                   doc=staff.LiveDoc(remote.local_machine(), document),
                                   showrunner_log=staff.ShowrunnerLog(Path("sample-log.md")),
                                   current_session=showrunner_id)
        rows = tuple(replace(row, parent=staff.ReportsTo(showrunner_id)) if ancestor and row.id == owner.id else row
                     for row in members.rows)
        updated = staff.StaffSnapshot((*rows, showrunner))
        _ = self.enterContext(mock.patch.object(staff, "authority_snapshot", return_value=updated))

    def test_push_records_and_replaces_rounds(self) -> None:
        self.assertEqual(self.push("disk", self.first), "example-disk-r1\n")
        self.assertEqual(self.branches()["example-disk-r1"], self.first)
        row = self.rows()["example-disk-r1"]
        self.assertEqual((row["commit"], row["item"], row["kind"], row["unit"], row["staff_id"]),
                         (self.first, "disk", "hash", "example", os.environ["CODEX_THREAD_ID"]))
        output = self.push("disk", self.second, "--run", "fixture-run")
        self.assertIn("branch: deleted — origin/example-disk-r1\n", output)
        self.assertEqual(output.splitlines()[-1], "example-disk-r2")
        self.assertEqual(self.branches(), {"example-disk-r2": self.second, "main": self.second})
        rows = self.rows()
        self.assertEqual(rows["example-disk-r1"]["state"], "deleted")
        self.assertEqual((rows["example-disk-r2"]["kind"], rows["example-disk-r2"]["use_id"]), ("run", "fixture-run"))

    def test_push_saves_an_older_round_that_the_new_commit_lacks(self) -> None:
        tree = self.git(self.checkout, "rev-parse", "main^{tree}")
        dropped = self.git(self.checkout, "commit-tree", tree, "-p", self.first, "-m", "Dropped round")
        _ = self.push("disk", dropped)
        ref = f"refs/rescue/discarded/example-disk-r1/{dropped[:12]}"
        _ = self.git(self.checkout, "update-ref", ref, self.first)

        output = self.push("disk", self.second)

        self.assertIn(f"{ref} does not hold {dropped}", output)
        self.assertEqual(self.branches()["example-disk-r1"], dropped)
        self.assertEqual(self.rows()["example-disk-r1"]["state"], "pushed")

        _ = self.git(self.checkout, "update-ref", "-d", ref)
        output = self.push("disk", self.second)

        self.assertNotIn("example-disk-r1", self.branches())
        self.assertEqual(self.git(self.checkout, "rev-parse", ref), dropped)
        self.assertIn(f"branch: saved — {ref}: git push origin {dropped}:refs/heads/example-disk-r1\n", output)
        # The new commit holds the older round, so the round needs no hidden copy.
        self.assertNotIn("example-disk-r2", self.branches())
        self.assertEqual(self.git(self.checkout, "for-each-ref", "--format=%(refname)", "refs/rescue"), ref)

    def test_next_push_rechecks_a_tip_after_copy_use_ends(self) -> None:
        _ = self.push("disk", self.first)
        with build_copies.take_copy(self.checkout, self.first, showrunner="tools", unit="example",
                                    work="test", purpose="tip use") as copy:
            link = self.root / "alias.git"
            link.symlink_to(self.origin, target_is_directory=True)
            _ = self.git(self.checkout, "remote", "set-url", "origin", link.as_uri())
            output = self.push("disk", self.second)
            self.assertIn(f"numbered copy {copy.path} holds the commit", output)
            self.assertEqual(self.branches()["example-disk-r1"], self.first)
            self.assertEqual(self.rows()["example-disk-r1"]["state"], "waits for its use to end")
        _ = self.push("other-item", self.second)
        self.assertNotIn("example-disk-r1", self.branches())
        self.assertEqual(self.rows()["example-disk-r1"]["state"], "deleted")

    def write_copy_sidecars(self, repository: str) -> Path:
        copy = build_folders.copy_path(repository, "worker", 1)
        copy.parent.mkdir(parents=True)
        copy.with_suffix(".lock").touch()
        _ = build_folders.lease_path(copy).write_text("{", encoding="utf-8")
        return copy

    def test_copy_use_skips_a_free_build_copy_without_a_prepared_source(self) -> None:
        _ = self.push("disk", self.first)
        tip = tips.Tip.read(self.rows()["example-disk-r1"])
        spec = build_folders.BuildFolderSpec(kind="copy", parent=build_folders.build_root(), suffix_length=0,
                                             repository="sample", unit="example", number=1,
                                             copy_checkout=build_folders.CopyCheckout(self.checkout, self.first))
        with build_folders.copy_build_folder(spec) as path:
            self.assertIn(f"numbered copy {path} holds the commit",
                          tips.copy_use(tips.copy_leases(self.checkout, tip.origin), tip.commit))
        fields = build_folders.folder_lease_fields(path)
        self.assertIs(fields["ready"], False)
        self.assertIs(fields["released"], True)
        self.assertEqual(tips.copy_use(tips.copy_leases(self.checkout, tip.origin), tip.commit), "")

    def test_free_copy_sidecars_without_a_folder_do_not_keep_a_tip(self) -> None:
        copy = self.write_copy_sidecars("sample")
        _ = self.push("disk", self.first)

        output = self.push("disk", self.second)
        self.assertIn("branch: deleted — origin/example-disk-r1", output)
        self.assertNotIn("example-disk-r1", self.branches())
        self.assertEqual(self.rows()["example-disk-r1"]["state"], "deleted")
        self.assertFalse(copy.exists())
        self.assertTrue(copy.with_suffix(".lock").is_file())
        self.assertTrue(build_folders.lease_path(copy).is_file())

    def test_an_unreadable_lease_in_another_repository_allows_tip_deletion(self) -> None:
        copy = self.write_copy_sidecars("other")
        _ = self.push("disk", self.first)
        with copy.with_suffix(".lock").open("r+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _ = self.push("disk", self.second)
        self.assertNotIn("example-disk-r1", self.branches())
        self.assertEqual(self.rows()["example-disk-r1"]["state"], "deleted")

    def test_a_held_copy_of_the_same_commit_in_another_repository_allows_tip_deletion(self) -> None:
        _ = self.push("disk", self.first)
        _ = self.git(self.checkout, "remote", "set-url", "origin", str(self.root / "other.git"))
        with build_copies.take_copy(self.checkout, self.first, showrunner="tools", unit="example",
                                    work="test", purpose="tip use") as copy:
            self.assertEqual(copy.path.parent.parent.name, "other")
            _ = self.git(self.checkout, "remote", "set-url", "origin", str(self.origin))
            _ = self.push("disk", self.second)
        self.assertNotIn("example-disk-r1", self.branches())

    def test_held_copy_with_an_unreadable_lease_keeps_a_tip(self) -> None:
        copy = self.write_copy_sidecars("sample")
        copy.mkdir()
        _ = self.push("disk", self.first)

        with copy.with_suffix(".lock").open("r+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            output = self.push("disk", self.second)
            self.assertIn(f"cannot read the copy lease at {copy}", output)
            self.assertEqual(self.branches()["example-disk-r1"], self.first)
            self.assertEqual(self.rows()["example-disk-r1"]["state"], "waits for its use to end")

    def test_changed_origin_tip_stays(self) -> None:
        _ = self.push("disk", self.first)
        _ = self.git(self.checkout, "push", "origin", f"{self.second}:refs/heads/example-disk-r1")
        output = self.push("disk", self.second)
        self.assertIn("example-disk-r1: the origin tip changed", output)
        self.assertEqual(self.branches()["example-disk-r1"], self.second)
        row = self.rows()["example-disk-r1"]
        self.assertEqual((row["commit"], row["state"]), (self.first, "pushed"))

    def test_existing_unrecorded_round_is_never_adopted(self) -> None:
        _ = self.git(self.checkout, "push", "origin", f"{self.first}:refs/heads/example-disk-r1")
        status, output, error = self.command("push", "--item", "disk", self.second)
        self.assertEqual((status, output), (1, ""), error)
        self.assertEqual(self.branches()["example-disk-r1"], self.first)
        self.assertEqual(self.rows(), {})

    def test_push_records_an_interrupted_round_at_the_same_commit(self) -> None:
        _ = self.git(self.checkout, "push", "origin", f"{self.first}:refs/heads/example-disk-r1")
        self.assertEqual(self.push("disk", self.first), "example-disk-r1\n")
        row = self.rows()["example-disk-r1"]
        self.assertEqual((row["commit"], row["state"], row["use_id"], row["deleted_at"]),
                         (self.first, "pushed", "", ""))
        output = self.push("disk", self.second)
        self.assertIn("branch: deleted — origin/example-disk-r1", output)
        self.assertEqual(self.branches(), {"example-disk-r2": self.second, "main": self.second})

    def test_simultaneous_pushes_get_distinct_rounds(self) -> None:
        start = Barrier(2, timeout=5)

        def push(commit: str) -> int:
            _ = start.wait()
            return tips.main(("push", "--item", "disk", commit))

        with (chdir(self.checkout), redirect_stdout(io.StringIO()) as stdout,
              redirect_stderr(io.StringIO()) as stderr, ThreadPoolExecutor(max_workers=2) as pool):
            statuses = tuple(pool.map(push, (self.first, self.second)))
        self.assertEqual(statuses, (0, 0), stderr.getvalue())
        self.assertEqual(set(stdout.getvalue().splitlines()) & {"example-disk-r1", "example-disk-r2"},
                         {"example-disk-r1", "example-disk-r2"})
        rows = self.rows()
        self.assertEqual({row["commit"] for row in rows.values()}, {self.first, self.second})
        self.assertEqual(rows["example-disk-r1"]["state"], "deleted")
        self.assertEqual(self.branches(), {"example-disk-r2": rows["example-disk-r2"]["commit"], "main": self.second})

    def test_name_protects_other_units_and_main_and_defers_replacement(self) -> None:
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "01876a32-0000-7000-8000-000000000002"}):
            _ = self.push("disk", self.first)
        _ = self.git(self.checkout, "push", "origin", f"{self.first}:refs/heads/legacy-disk")
        for branch, reason in (("other-disk-r1", "another unit owns"), ("main", "main is long-lived")):
            with self.subTest(branch=branch):
                status, output, error = self.command("name", "--replaced", "legacy-disk", branch)
                self.assertEqual((status, output), (1, ""))
                self.assertIn(reason, error)
                self.assertNotIn("legacy-disk", self.rows())
        before = self.branches()
        self.assertEqual(self.command("name", "--replaced", "legacy-disk"), (0, "", ""))
        self.assertEqual(self.branches(), before)
        row = self.rows()["legacy-disk"]
        self.assertEqual((row["kind"], row["commit"]), ("replaced", self.first))
        _ = self.push("disk", self.second)
        self.assertNotIn("legacy-disk", self.branches())
        self.assertEqual(self.branches()["other-disk-r1"], self.first)

    def test_origin_aliases_do_not_transfer_a_tip_to_another_unit(self) -> None:
        _ = self.push("disk", self.first)
        alias = self.origin.as_uri()
        link = self.root / "alias.git"
        link.symlink_to(self.origin, target_is_directory=True)
        _ = self.git(self.checkout, "config", f"url.{alias}.insteadOf", "fixture-origin:")
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "01876a32-0000-7000-8000-000000000002"}):
            for url in (alias, "fixture-origin:", link.as_uri()):
                with self.subTest(url=url):
                    _ = self.git(self.checkout, "remote", "set-url", "origin", url)
                    status, output, error = self.command("name", "--replaced", "example-disk-r1")
                    self.assertEqual((status, output), (1, ""))
                    self.assertIn("another unit owns", error)
            _ = self.push("disk", self.second)
        self.assertEqual(self.branches().get("example-disk-r1"), self.first)
        self.assertEqual(self.rows()["example-disk-r1"]["unit"], "example")
        self.assertIn("branch: deleted — origin/example-disk-r1", self.push("disk", self.second))

    def test_production_and_live_worktree_branches_stay(self) -> None:
        for branch in ("production", "live-worktree"):
            _ = self.git(self.checkout, "push", "origin", f"{self.first}:refs/heads/{branch}")
        self.assertEqual(self.command("name", "--replaced", "production", "live-worktree"), (0, "", ""))
        integration = self.root / "integration"
        _ = self.git(self.checkout, "worktree", "add", "-qb", "production", str(integration), self.first)
        self.register_production(integration)
        linked = self.root / "linked"
        _ = self.git(self.checkout, "worktree", "add", "-qb", "live-worktree", str(linked), self.first)
        for branch, reason in (("production", "uses this production merge branch"),
                               ("live-worktree", f"worktree {linked} uses this branch")):
            with self.subTest(branch=branch):
                status, output, error = self.command("name", "--replaced", branch)
                self.assertEqual((status, output), (1, ""))
                self.assertIn(reason, error)
        _ = self.push("disk", self.second)
        for branch in ("production", "live-worktree"):
            self.assertEqual(self.branches()[branch], self.first)
            self.assertEqual(self.rows()[branch]["state"], "pushed")

    def batch_record_path(self, *, ancestor: bool = True, branch: str = "production") -> Path:
        integration = self.root / "integration"
        _ = self.git(self.checkout, "worktree", "add", "-qb", "production", str(integration), self.first)
        self.register_production(integration, ancestor=ancestor)
        record = Path(self.git(integration, "rev-parse", "--git-dir")) / "checkpoint-batches" / branch
        record.parent.mkdir(parents=True)
        return record

    def test_batch_resume_in_a_linked_production_keeps_the_tip(self) -> None:
        record = self.batch_record_path()
        _ = record.write_text(f"{self.first}\tother 1 {self.first} --started 2026-12-02T00:00Z\nin-flight\t-\n")
        _ = self.push("disk", self.first)
        output = self.push("disk", self.second)
        self.assertIn(f"a batch resume record may use this tip ({record})", output)
        self.assertEqual(self.branches()["example-disk-r1"], self.first)
        self.assertEqual(self.rows()["example-disk-r1"]["state"], "waits for its use to end")
        record.unlink()
        self.assertIn("branch: deleted — origin/example-disk-r1", self.push("audit", self.second))

    def test_batch_in_another_production_keeps_only_named_tips(self) -> None:
        record = self.batch_record_path(ancestor=False, branch="old/release/production")
        matching = f"{self.first}\tother 1 {self.first} --started 2026-12-02T00:00Z\n"
        _ = record.write_text(matching + "in-flight\t-\n")
        _ = self.push("disk", self.first)
        output = self.push("disk", self.second)
        self.assertIn(f"a batch resume record may use this tip ({record})", output)
        self.assertEqual(self.branches().get("example-disk-r1"), self.first)
        self.assertEqual(self.rows()["example-disk-r1"]["state"], "waits for its use to end")

        _ = record.write_text(matching.removesuffix("\n"))
        output = self.push("audit", self.second)
        self.assertIn(f"cannot read the batch resume record ({record})", output)
        self.assertEqual(self.branches().get("example-disk-r1"), self.first)
        self.assertEqual(self.rows()["example-disk-r1"]["state"], "waits for its use to end")

        _ = record.write_text(f"{self.second}\tother 2 {self.second} --started 2026-12-02T00:00Z\nin-flight\t-\n")
        self.assertIn("branch: deleted — origin/example-disk-r1", self.push("audit", self.second))
        self.assertNotIn("example-disk-r1", self.branches())

    def test_batch_in_the_common_git_directory_keeps_the_tip(self) -> None:
        record = self.checkout / ".git/checkpoint-batches/old/production"
        record.parent.mkdir(parents=True)
        _ = record.write_text(f"{self.second}\tother 2 {self.second}\nin-flight\t{self.first}\n")
        _ = self.push("disk", self.first)
        output = self.push("disk", self.second)
        self.assertIn(f"a batch resume record may use this tip ({record})", output)
        self.assertEqual(self.branches().get("example-disk-r1"), self.first)

    def test_batch_in_the_callers_separate_git_directory_keeps_the_tip(self) -> None:
        common = self.checkout / ".git"
        linked = self.root / "linked"
        _ = self.git(self.checkout, "worktree", "add", "--detach", str(linked), self.first)
        original = Path(self.git(linked, "rev-parse", "--absolute-git-dir"))
        separate = self.root / "linked-git"
        _ = original.rename(separate)
        _ = (linked / ".git").write_text(f"gitdir: {separate}\n")
        _ = (separate / "commondir").write_text(f"{common}\n")
        record = separate / "checkpoint-batches/old/production"
        record.parent.mkdir(parents=True)
        _ = record.write_text(f"{self.first}\tother 1 {self.first}\nin-flight\t-\n")
        self.checkout = linked
        _ = self.push("disk", self.first)
        output = self.push("disk", self.second)
        self.assertIn(f"a batch resume record may use this tip ({record})", output)
        self.assertEqual(self.branches().get("example-disk-r1"), self.first)

    def test_empty_batch_staging_files_allow_tip_deletion(self) -> None:
        record = self.batch_record_path()
        staging = (record.with_name(".production.1234.fixture.tmp"),
                   record.with_name(".production.0.locked.tmp"))
        for path in staging:
            path.touch()
        _ = self.push("disk", self.first)
        output = self.push("disk", self.second)
        self.assertIn("branch: deleted — origin/example-disk-r1", output)
        self.assertNotIn("example-disk-r1", self.branches())
        for path in staging:
            self.assertTrue(path.is_file())

    def assert_batch_inspection_keeps_tip(self, path: Path) -> None:
        _ = self.push("disk", self.first)
        output = self.push("disk", self.second)
        self.assertIn(f"cannot read the batch resume record ({path})", output)
        self.assertEqual(self.branches().get("example-disk-r1"), self.first)
        self.assertEqual(self.rows()["example-disk-r1"]["state"], "waits for its use to end")

    def test_an_unreadable_batch_folder_keeps_the_tip(self) -> None:
        record = self.batch_record_path(branch="unreadable/production")
        _ = record.write_text(f"{self.first}\tother 1 {self.first}\nin-flight\t-\n")
        open_entry = os.open

        def refuse_folder(path: str | bytes | os.PathLike[str], flags: int, mode: int = 0o777,
                          *, dir_fd: int | None = None) -> int:
            if os.fspath(path) == "unreadable" and dir_fd is not None:
                raise PermissionError("fixture denies access")
            return open_entry(path, flags, mode, dir_fd=dir_fd)

        with mock.patch.object(os, "open", side_effect=refuse_folder):
            self.assert_batch_inspection_keeps_tip(record.parent)

    def test_a_symbolic_link_batch_folder_keeps_the_tip(self) -> None:
        record = self.batch_record_path(branch="old/production")
        external = self.root / "external-records"
        external.mkdir()
        record.parent.rmdir()
        record.parent.symlink_to(external, target_is_directory=True)
        self.assert_batch_inspection_keeps_tip(record.parent)

    def test_a_fifo_in_a_batch_folder_keeps_the_tip(self) -> None:
        record = self.batch_record_path(branch="old/production")
        os.mkfifo(record)
        self.assert_batch_inspection_keeps_tip(record)

    def test_an_oversized_batch_record_keeps_the_tip(self) -> None:
        record = self.batch_record_path(branch="old/production")
        _ = record.write_text(f"{self.second}\tother 2 {self.second} {'x' * 256}\nin-flight\t-\n")
        with mock.patch.object(merge_checkpoint, "BATCH_RESUME_MAX_BYTES", 256):
            self.assert_batch_inspection_keeps_tip(record)

    def test_retention_uses_the_configured_age(self) -> None:
        self.write_tip_config(5)
        for revision in (self.first, self.second, self.second):
            _ = self.push("disk", revision)
        rows = self.rows()
        rows["example-disk-r1"]["deleted_at"] = (datetime.now(UTC) - timedelta(days=6)).isoformat()
        rows["example-disk-r2"]["deleted_at"] = (datetime.now(UTC) - timedelta(days=4)).isoformat()
        _ = self.ledger_path().write_text("".join(json.dumps(row) + "\n" for row in rows.values()))
        _ = self.push("disk", self.second)
        self.assertEqual(tuple(self.rows()), ("example-disk-r2", "example-disk-r3", "example-disk-r4"))

    def test_worktree_record_supplies_the_phase_short_name(self) -> None:
        config = worktree_records.record_file(self.checkout)
        config.parent.mkdir(parents=True)
        _ = config.write_text(json.dumps({
            "version": 2, "path": str(self.checkout), "branch": "main", "repo": "sample", "base": self.first,
            "merge_branch": "main", "owner": "example", "made_at": datetime.now(UTC).isoformat(),
            "unit": "example", "short_name": "phase-name", "output": str(self.root / "build/sample/example/phase-name"),
        }))
        status, output, error = self.command("push", "--item", "other-item", self.first)
        self.assertEqual((status, output), (1, ""))
        self.assertIn("--item differs", error)
        self.assertEqual(self.command("push", "--batch", "join-example", self.first),
                         (0, "example-phase-name-r1\n", ""))
        row = self.rows()["example-phase-name-r1"]
        self.assertEqual((row["kind"], row["use_id"]), ("batch", "join-example"))

    def stub_peer(self) -> Path:
        """Run the SSH reader against a second private checkout."""
        checkout = self.root / "rust/sample"
        checkout.mkdir(parents=True)
        _ = self.git(checkout, "init", "-qb", "main")
        _ = self.git(checkout, "remote", "add", "origin", str(self.origin))
        _ = commit_repository(checkout, "peer", allow_empty=True)
        stub = self.root / "ssh"
        _ = stub.write_text(f"#!{sys.executable}\n" + """
import os, shlex, sys
with open("ssh-calls", "a") as log:
    print(sys.argv[3], file=log)
if os.path.exists("offline"):
    sys.exit(1)
program = shlex.split(sys.argv[-1])
os.execv(sys.executable, [sys.executable, *program[1:]])
""")
        stub.chmod(0o755)
        os.environ["PATH"] = f"{self.root}{os.pathsep}{os.environ['PATH']}"
        return checkout

    def test_landed_list_includes_unrecorded_branches_without_changing_refs_or_records(self) -> None:
        peer = self.stub_peer()
        phase = self.root / "phase"
        _ = self.git(peer, "worktree", "add", "-qb", "remote-phase", str(phase))
        third = commit_repository(self.checkout, "later", allow_empty=True)
        _ = self.push("late", third)
        # Advance origin main without putting the new commit in the caller's object store.
        new_main = self.git(self.origin, "commit-tree", "main^{tree}", "-p", "main", "-m", "remote change")
        _ = self.git(self.origin, "update-ref", "refs/heads/main", new_main)
        _ = self.git(self.origin, "update-ref", "refs/heads/topic", new_main)
        _ = self.git(self.checkout, "push", "origin", f"{self.second}:refs/heads/remote-phase",
                     f"{self.first}:refs/heads/release-example-0.1.0")
        heads = self.branches()
        refs = self.git(self.checkout, "show-ref")
        ledger = self.ledger_path().read_bytes()
        first = datetime.fromtimestamp(int(self.git(self.origin, "show", "-s", "--format=%ct", self.first)), UTC)
        latest = datetime.fromtimestamp(int(self.git(self.origin, "show", "-s", "--format=%ct", new_main)), UTC)
        second = datetime.fromtimestamp(int(self.git(self.checkout, "show", "-s", "--format=%ct", self.second)), UTC)

        status, output, error = self.command("landed", "--list")

        self.assertEqual((status, error), (0, ""))
        self.assertEqual(output.splitlines(), [
            f"{self.origin}: 5 branches, 3 finished, 1 can go, 1 stay, 1 release",
            f"can go\ttopic\t{new_main}\t{latest.date()}\t",
            f"release\trelease-example-0.1.0\t{self.first}\t{first.date()}\t",
            f"stays\tremote-phase\t{self.second}\t{second.date()}\tworktree {phase} uses this branch",
        ])
        self.assertEqual((self.checkout / "ssh-calls").read_text().splitlines(), [remote.other_machine()])
        self.assertEqual(self.branches(), heads)
        self.assertEqual(self.git(self.checkout, "show-ref"), refs)
        self.assertEqual(self.ledger_path().read_bytes(), ledger)
        _ = self.git(self.checkout, "push", "origin", f"{third}:refs/heads/unfinished")
        heads = self.branches()
        tree = staff.PresentWorktree(remote.other_machine().upper(), phase)
        member = replace(staff.authority_snapshot().rows[0], worktree=tree)
        with mock.patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot((member,))):
            status, output, error = self.command("landed", "--list")
        self.assertEqual((status, error), (0, ""))
        self.assertIn("6 branches, 3 finished", output)
        self.assertNotIn("unfinished", output)
        self.assertIn(f"{member.name} has a present worktree on this branch", output)

        _ = self.git(phase, "switch", "--detach")
        rebase = Path(self.git(phase, "rev-parse", "--absolute-git-dir")) / "rebase-merge"
        rebase.mkdir()
        _ = (rebase / "head-name").write_text("refs/heads/remote-phase\n")
        status, output, error = self.command("landed", "--list")
        self.assertEqual((status, error), (0, ""))
        self.assertIn(f"stays\tremote-phase\t{self.second}\t{second.date()}\t"
                      + "remote-phase: a registered worktree holds this branch for a Git operation", output)

        _ = self.git(peer, "remote", "set-url", "--push", "origin", str(self.root / "other/sample.git"))
        status, output, error = self.command("landed", "--list")
        self.assertEqual((status, error), (0, ""))
        self.assertIn("0 can go, 2 stay, 1 release", output)
        self.assertEqual(output.count("ValueError: the peer checkout has a different origin"), 2)
        (self.checkout / "offline").touch()
        status, output, error = self.command("landed", "--list")
        self.assertEqual((status, error), (0, ""))
        self.assertIn("0 can go, 2 stay, 1 release", output)
        self.assertEqual(output.count(f"{remote.other_machine()}: cannot read worktrees"), 2)
        self.assertEqual(self.command("landed"), (0, "", ""))
        self.assertEqual(self.branches(), heads)

    def test_landed_list_refuses_unreadable_history(self) -> None:
        _ = self.stub_peer()
        run = tips.git

        def broken(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
            if args[0] == "rev-list":
                return subprocess.CompletedProcess(args, 0, "bad history\n", "")
            return run(path, *args)

        with mock.patch.object(tips, "git", broken):
            self.assertEqual(self.command("landed", "--list"), (1, "", "tips: invalid main history\n"))
        self.assertFalse(self.ledger_root.exists())

    def test_landed_list_protects_present_worktrees_and_production(self) -> None:
        _ = self.stub_peer()
        for branch in ("linked", "unit", "production"):
            _ = self.git(self.checkout, "worktree", "add", "-qb", branch, str(self.root / branch), self.first)
            _ = self.git(self.checkout, "push", "origin", branch)
        self.register_production(self.root / "production")
        members = staff.authority_snapshot()
        tree = staff.PresentWorktree(remote.local_machine(), self.root / "unit")
        rows = tuple(replace(row, worktree=tree) if row.name == "example" else row for row in members.rows)
        saved = worktree_records.WorktreeRecord(2, str(tree.path), "", "sample", self.first, "main", "example",
                                                datetime.now(UTC).isoformat())
        with mock.patch.object(worktrees, "checkout_record", return_value=saved):
            self.assertEqual(worktrees.branch_keep_reason(self.checkout, "unused", staff.StaffSnapshot(rows)), "")
        runner, = members.find(kind="showrunner")
        for kind, unit_kind in (("showrunner", "unit"), ("test_showrunner", "test_unit")):
            with self.subTest(kind=kind):
                team = tuple(replace(row, kind=kind) if row.id == runner.id
                             else replace(row, kind=unit_kind) if row.parent == staff.ReportsTo(runner.id)
                             else row for row in rows)
                with mock.patch.object(staff, "authority_snapshot", return_value=staff.StaffSnapshot(team)) as read:
                    status, output, error = self.command("landed", "--list")
                self.assertEqual((status, error), (0, ""))
                read.assert_called_once_with()
                self.assertIn("0 can go, 3 stay", output)
                for name, reason in (("unit", "example has a present worktree on this branch"),
                                     ("production", "sample uses this production merge branch"),
                                     ("linked", f"worktree {self.root / 'linked'} uses this branch")):
                    with self.subTest(name=name):
                        self.assertTrue(any(line.startswith(f"stays\t{name}\t") and line.endswith(reason)
                                            for line in output.splitlines()), output)

    def test_landed_list_protects_copies_and_checkpoints(self) -> None:
        _ = self.stub_peer()
        _ = self.git(self.checkout, "push", "origin", f"{self.first}:refs/heads/topic")
        with build_copies.take_copy(self.checkout, self.first, showrunner="tools", unit="example",
                                    work="test", purpose="tip use") as copy:
            status, output, error = self.command("landed", "--list")
            self.assertEqual((status, error), (0, ""))
            self.assertIn(f"numbered copy {copy.path} holds the commit", output)
        with land_runs.landing([self.first[:12]]):
            status, output, error = self.command("landed", "--list")
            self.assertEqual((status, error), (0, ""))
            self.assertIn("a running checkpoint names the commit", output)
        line = land_queue.line_path()
        line.parent.mkdir(parents=True, exist_ok=True)
        for data, reason in ((json.dumps([{"commits": [self.first], "label": "test", "batch": ""}]),
                              "queued checkpoint test names the commit"), ("{", "cannot check live use"),
                             ("{}", "invalid checkpoint queue")):
            with self.subTest(data=data):
                _ = line.write_text(data)
                status, output, error = self.command("landed", "--list")
                self.assertEqual((status, error), (0, ""))
                self.assertIn("stays\ttopic\t", output)
                self.assertIn(reason, output)

    def test_landed_deletes_tips_on_main_and_keeps_a_held_copy_tip(self) -> None:
        third = commit_repository(self.checkout, "third", allow_empty=True)
        _ = self.push("disk", self.first)
        _ = self.push("audit", self.second)
        _ = self.push("late", third)
        with build_copies.take_copy(self.checkout, self.second, showrunner="tools", unit="example",
                                    work="test", purpose="tip use") as copy:
            status, output, error = self.command("landed")
        self.assertEqual((status, error), (0, ""))
        self.assertIn("branch: deleted — origin/example-disk-r1\n", output)
        self.assertIn(f"numbered copy {copy.path} holds the commit", output)
        self.assertEqual(self.branches(), {"example-audit-r1": self.second, "example-late-r1": third,
                                           "main": self.second})
        states = {branch: row["state"] for branch, row in self.rows().items()}
        self.assertEqual(states, {"example-disk-r1": "deleted", "example-audit-r1": "waits for its use to end",
                                  "example-late-r1": "pushed"})

    def test_landed_ends_a_waiting_tip_while_a_queue_step_of_its_unit_waits(self) -> None:
        reading = head_reading()
        view = replace(reading.view, waiting=(replace(reading.view.waiting[0], unit="example"),))
        with mock.patch.object(admission_client, "view", return_value=replace(reading, view=view)):
            _ = self.push("disk", self.first)
            output = self.push("disk", self.second)
            self.assertIn("a waiting queue run has no recorded commit", output)
            self.assertEqual(self.rows()["example-disk-r1"]["state"], "waits for its use to end")

            status, output, error = self.command("landed")

        self.assertEqual((status, error), (0, ""))
        self.assertEqual(self.branches(), {"main": self.second})
        self.assertEqual({row["state"] for row in self.rows().values()}, {"deleted"})

    def write_run(self, name: str, *, finished_at: str = "") -> Path:
        path = self.root / "detached_runs" / f"{name}.json"
        path.parent.mkdir(exist_ok=True)
        record: dict[str, object] = {
            "run_id": name, "status": "finished" if finished_at else "running", "session_dir": "", "worker": "",
            "staff_id": "", "label": name, "command": ["true"], "log": "", "started_at": 1.0, "pid": 1,
            "director_dir": "", "done_message_file": ""}
        if finished_at:
            record["finished_at"] = finished_at
        _ = path.write_text(json.dumps(record), encoding="utf-8")
        return path

    def report_fixture(self) -> tuple[mock.Mock, mock.Mock]:
        """Replace the send with a command that prints a sent result. Give the send and recipient mocks."""
        sent = [sys.executable, "-c", "print('SENT: fixture')"]
        send = self.enterContext(mock.patch.object(session_send, "send_argv", return_value=sent))
        _ = self.enterContext(mock.patch.object(send_budget, "seconds", return_value=15))
        recipient = self.enterContext(mock.patch.object(
            producer_map, "kept_branch_recipient",
            return_value=duty_alert.Recipient(staff.StaffId("01876a32-0000-7000-8000-000000000009"))))
        return send, recipient

    @staticmethod
    def sent_texts(send: mock.Mock) -> list[str]:
        calls = [cast(tuple[str, ...], call.args) for call in send.call_args_list]
        return [call[call.index("--text") + 1] for call in calls]

    def test_landed_reports_the_branches_of_ended_runs_in_one_message_one_time(self) -> None:
        send, recipient = self.report_fixture()
        third = commit_repository(self.checkout, "third", allow_empty=True)
        fourth = commit_repository(self.checkout, "fourth", allow_empty=True)
        _ = self.push("disk", third, "--run", str(self.write_run("one", finished_at="2026-12-13T03:08:00+00:00")))
        _ = self.push("audit", fourth, "--run", str(self.write_run("two", finished_at="2026-12-13T04:00:00+00:00")))

        self.assertEqual(self.command("landed"), (0, "", ""))
        self.assertEqual(self.command("landed"), (0, "", ""))

        text, = self.sent_texts(send)
        self.assertEqual(text, "\n".join((
            "The runs of 2 branches ended, and some of their commits are not on main. The branches stay.",
            "- example-disk-r1: unit example, item disk, run ended Dec 13 03:08 UTC, 1 commit not on main",
            "- example-audit-r1: unit example, item audit, run ended Dec 13 04:00 UTC, 2 commits not on main",
            "Decide with the showrunner of each unit: bring the commits to main, or give up the branch. "
            + "The tool deletes a branch when each of its commits is on main.")))
        self.assertEqual({call.args[0] for call in recipient.call_args_list}, {tips.caller_unit().id})
        self.assertEqual(self.branches(), {"example-disk-r1": third, "example-audit-r1": fourth, "main": self.second})
        self.assertEqual({row["state"] for row in self.rows().values()}, {"pushed"})
        self.assertEqual(self.git(self.checkout, "for-each-ref", "--format=%(refname)"),
                         "refs/heads/main\nrefs/remotes/origin/main")

    def test_landed_does_not_report_a_live_run_an_absent_record_or_a_branch_on_main(self) -> None:
        send, _ = self.report_fixture()
        third = commit_repository(self.checkout, "third", allow_empty=True)
        _ = self.push("live", third, "--run", str(self.write_run("live")))
        _ = self.push("absent", third, "--run", str(self.root / "detached_runs" / "absent.json"))
        _ = self.push("bare", third, "--run", "bare")
        _ = self.push("moved", third, "--run", str(self.write_run("moved", finished_at="2026-12-13T03:08:00+00:00")))
        _ = self.git(self.origin, "update-ref", "refs/heads/example-moved-r1", self.first)
        _ = self.push("done", self.first, "--run", str(self.write_run("done", finished_at="2026-12-13T03:08:00+00:00")))

        status, output, error = self.command("landed")

        self.assertEqual((status, error), (0, ""))
        self.assertIn("branch: deleted — origin/example-done-r1", output)
        send.assert_not_called()

    def test_landed_reports_to_the_producer_of_each_unit(self) -> None:
        send, recipient = self.report_fixture()

        def receiver(member: staff.StaffId, _members: staff.StaffSnapshot) -> duty_alert.Recipient:
            return duty_alert.Recipient(member)

        recipient.side_effect = receiver
        third = commit_repository(self.checkout, "third", allow_empty=True)
        _ = self.write_run("live-unit", finished_at="2026-12-13T03:08:00+00:00")
        _ = self.push("disk", third, "--run", "live-unit")
        _ = self.push("audit", third, "--run", str(self.write_run("gone-unit", finished_at="2026-12-13T03:08:00+00:00")))
        live = tips.caller_unit()
        gone, parent, stranger = (staff.StaffId(f"01876a32-0000-7000-8000-00000000000{digit}") for digit in (4, 5, 6))
        ledger = self.ledger_path()
        _ = ledger.write_text("".join(
            json.dumps(row | {"staff_id": gone} if branch == "example-audit-r1" else row) + "\n"
            for branch, row in self.rows().items()), encoding="utf-8")
        _ = cast(object, self.enterContext(
            mock.patch.dict(os.environ, SHUTDOWN_STATE_DIR=str(self.root / "shutdown"))))
        folder = retired_units.record_folder()
        folder.mkdir(parents=True)
        for identity, retired, owner in ((gone, 1, parent), (stranger, 2, stranger)):
            _ = (folder / f"{identity}.json").write_text(json.dumps(
                {"staff_id": identity, "name": "example", "former_names": [], "retired_ns": retired, "parent": owner}))
        members = staff.StaffSnapshot((replace(live, run=staff.OpenRun(self.root)),))
        with mock.patch.object(staff, "authority_snapshot", return_value=members):
            self.assertEqual(self.command("landed"), (0, "", ""))

        sent = {call.args[1]: text for call, text in zip(send.call_args_list, self.sent_texts(send), strict=True)}
        self.assertEqual(set(sent), {duty_alert.Recipient(live.id).address, duty_alert.Recipient(parent).address})
        self.assertIn("example-disk-r1", sent[duty_alert.Recipient(live.id).address])
        self.assertIn("example-audit-r1", sent[duty_alert.Recipient(parent).address])

    def test_landed_reports_a_queued_branch_one_time_and_passes_a_bad_tip(self) -> None:
        send, _ = self.report_fixture()
        send.return_value = [sys.executable, "-c", "print('QUEUED: fixture'); raise SystemExit(1)"]
        third = commit_repository(self.checkout, "third", allow_empty=True)
        _ = self.push("bad", third, "--run", str(self.write_run("bad", finished_at="2026-12-13T03:08:00+00:00")))
        _ = self.push("disk", third, "--run", str(self.write_run("one", finished_at="2026-12-13T03:08:00+00:00")))
        read = tips.ended_run

        def fail_one(repository: Path, origin: tips.Origin, tip: tips.Tip, main_tip: str,
                     members: staff.StaffSnapshot) -> tips.EndedRun | None:
            if tip.item == "bad":
                raise tips.Refused("no such commit")
            return read(repository, origin, tip, main_tip, members)

        with mock.patch.object(tips, "ended_run", side_effect=fail_one):
            for _attempt in range(2):
                self.assertEqual(self.command("landed"), (1, "", "tips: example-bad-r1: no such commit\n"))
        self.assertEqual(self.command("landed"), (0, "", ""))

        first, second = self.sent_texts(send)
        self.assertIn("example-disk-r1", first)
        self.assertNotIn("example-disk-r1", second)
        self.assertIn("example-bad-r1", second)

    def test_landed_sends_a_failed_report_again(self) -> None:
        send, _ = self.report_fixture()
        good = cast(list[str], send.return_value)
        send.return_value = [sys.executable, "-c", "raise SystemExit(3)"]
        third = commit_repository(self.checkout, "third", allow_empty=True)
        _ = self.push("disk", third, "--run", str(self.write_run("one", finished_at="2026-12-13T03:08:00+00:00")))

        status, _, error = self.command("landed")
        self.assertEqual(status, 1)
        self.assertIn("the report about 1 branch was not sent", error)
        send.return_value = good
        self.assertEqual(self.command("landed"), (0, "", ""))
        self.assertEqual(self.command("landed"), (0, "", ""))

        first, second = self.sent_texts(send)
        self.assertEqual(first, second)
        self.assertEqual(first, "The run of branch example-disk-r1 (unit example, item disk) ended Dec 13 03:08 UTC. "
                         + "1 of its commits is not on main. The branch stays. Decide with the showrunner of example: "
                         + "bring the commits to main, or give up the branch. "
                         + "The tool deletes the branch when each commit is on main.")

    def test_live_checkpoint_and_unknown_queue_commit_keep_tips(self) -> None:
        _ = self.push("disk", self.first)
        with land_runs.landing([self.first[:12]]):
            output = self.push("disk", self.second)
        self.assertIn("a running checkpoint names the commit", output)
        self.assertEqual(self.branches()["example-disk-r1"], self.first)
        reading = head_reading()
        for unit, keeps in (("example", True), ("", True), ("other", False)):
            step = replace(reading.view.waiting[0], unit=unit)
            view = replace(reading.view, waiting=(step,))
            with (self.subTest(unit=unit),
                  mock.patch.object(admission_client, "view", return_value=replace(reading, view=view))):
                output = self.push("audit", self.second)
                if keeps:
                    self.assertIn("a waiting queue run has no recorded commit", output)
                    self.assertEqual(self.branches()["example-disk-r1"], self.first)
                else:
                    self.assertIn("branch: deleted — origin/example-disk-r1", output)
                    self.assertNotIn("example-disk-r1", self.branches())



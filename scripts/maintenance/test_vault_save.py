"""Test the vault save with local fixture repositories."""
from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import cast, override
from unittest.mock import patch
from uuid import uuid4

from scripts.lib import land_main
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lint.memory_test_support import write_config_fixture
from scripts.maintenance import vault_commit, vault_save
from scripts.maintenance.settings import Part
from scripts.production import duty_alert, staff


def job_config_fixture() -> str:
    parts = "".join(
        f"parts.{part.value}.interval_seconds=120\nparts.{part.value}.timeout_seconds=60\n"
        for part in Part if part not in (Part.LOGINS, Part.VAULT_SAVE)
    )
    return """job.interval_seconds=120
job.timeout_seconds=120
parts.logins.interval_seconds=120
parts.logins.timeout_seconds=45
parts.vault_save.interval_seconds=180
parts.vault_save.timeout_seconds=30
vault.git_seconds=8
vault.named_paths=4
watchdog.dispatch_seconds=5
watchdog.recovery_seconds=20
watchdog.pass_dispatch_seconds=10
watchdog.result_seconds=25
""" + parts


class VaultSaveTests(unittest.TestCase):
    vault: Path = Path()
    origin: Path = Path()

    @override
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.vault = root / "rust" / "hanadocs"
        self.origin = root / "origin"
        self.vault.mkdir(parents=True)
        self.origin.mkdir()
        _ = write_config_fixture(root / "agent_notes.conf", job_config_fixture())
        _ = write_config_fixture(root / "user_zone.conf")
        _ = (root / "main_push_lock.conf").write_text("# whole: 1..\nrecord_days=1\n")
        self.enterContext(patch.dict(os.environ, {
            **fixture_git_environment(root),
            "CONF_DIR": str(root),
            "STAFF_FILE": str(root / "staff.json"),
        }, clear=True))
        _ = (root / "staff.json").write_text('{"schema": 2, "rows": []}\n', encoding="utf-8")
        _ = self.enterContext(patch.object(vault_save, "producer_folders", return_value=tuple(
            self.vault / name for name in ("bob", "brain", "dwight", "morty"))))
        _ = self.git("init", "-q", "-b", "main")
        _ = self.git("init", "-q", "--bare", "-b", "main", repo=self.origin)
        self.write(".gitignore", ".obsidian/\nsettings.local.json\n")
        self.write("remove.md", "Delete this note.\n")
        self.write("ux/kept.png", "The fixture represents a tracked image.\n")
        _ = self.git("add", "-A")
        _ = self.git("commit", "-m", "Fixture base")
        _ = self.git("remote", "add", "origin", str(self.origin))
        _ = self.git("push", "origin", "main")

    def git(self, *args: str, repo: Path | None = None) -> str:
        return os.fsdecode(self.git_output(*args, repo=repo)).rstrip("\n")

    def git_output(self, *args: str, repo: Path | None = None) -> bytes:
        return subprocess.run(
            ["git", "-C", str(repo or self.vault), *args], check=True, capture_output=True,
        ).stdout

    def write(self, name: str, text: str) -> None:
        path = self.vault / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(text, encoding="utf-8")

    def command(self, *args: str) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = vault_save.main(["--vault", str(self.vault), *args])
        return code, output.getvalue(), errors.getvalue()

    def scan(self) -> str:
        with patch.object(vault_save, "scan"):
            code, output, errors = self.command("first-save", "scan")
        self.assertEqual(code, 0, errors)
        return output.splitlines()[-1].removeprefix("Manifest hash ")

    def scan_with_gitleaks_report(self, mode: str, report: list[dict[str, object]] | str, *,
                                  findings_exit: bool = True) -> tuple[int, str, str]:
        tools = self.origin.parent / "scanner"
        tools.mkdir()
        scanner = tools / "nix"
        _ = scanner.write_text("\n".join((
            f"#!{sys.executable}",
            "import re, sys",
            "from pathlib import Path",
            "args = sys.argv[1:]",
            "assert '--redact=100' in args",
            "assert args[args.index('--report-format') + 1] == 'template'",
            "template = Path(args[args.index('--report-template') + 1])",
            f"assert template == Path({str(vault_save.SCAN_REPORT_TEMPLATE)!r})",
            "assert template.is_absolute()",
            "fields = set(re.findall(r'[A-Z][A-Za-z]+', template.read_text()))",
            "assert fields == {'File', 'StartLine', 'RuleID', 'Json'}",
            "assert args[args.index('--report-path') + 1] == '-'",
            f"if args[4] != {mode!r}:",
            "    sys.exit(0)",
            "report = sys.stdin.read()",
            "sys.stdout.write(report)",
            "print('Scanner diagnostic.', file=sys.stderr)",
            f"sys.exit(int(args[args.index('--exit-code') + 1]) if {findings_exit!r} else 0)",
            "",
        )), encoding="utf-8")
        scanner.chmod(0o700)
        result = subprocess.run(
            [sys.executable, "-m", "scripts.maintenance.vault_save", "--vault", str(self.vault), "first-save", "scan"],
            env={**os.environ, "PATH": os.pathsep.join((str(tools), os.environ["PATH"]))},
            input=report if isinstance(report, str) else "".join(json.dumps(row) + "\n" for row in report),
            check=False, capture_output=True, text=True,
        )
        return result.returncode, result.stdout, result.stderr

    def mark_first_save_published(self) -> None:
        _ = self.git("update-ref", vault_save.FIRST_SAVE_REF, "HEAD")

    def test_vault_save_waits_for_first_save(self) -> None:
        self.write("reviewed.md", "Save this after review.\n")
        base = self.git("rev-parse", "HEAD")
        index = self.vault / ".git/index"
        original = index.read_bytes()
        code, output, errors = self.command()
        self.assertEqual((code, output, errors), (0, "Vault save waits for the reviewed first save.\n", ""))
        self.assertEqual(self.git("rev-parse", "HEAD"), base)
        self.assertEqual(index.read_bytes(), original)
        self.assertEqual(self.git("status", "--short"), "?? reviewed.md")

        code, _, errors = self.command("first-save", "commit", self.scan())
        self.assertEqual(code, 0, errors)
        published = self.git("rev-parse", "main", repo=self.origin)
        self.assertNotEqual(published, base)
        self.assertEqual(self.git("show-ref", "--hash", "--verify", vault_save.FIRST_SAVE_REF), published)

        self.write("later.md", "Save this on the timer.\n")
        code, output, errors = self.command()
        self.assertEqual(code, 0, errors)
        self.assertIn("Saved 1 paths", output)
        self.assertEqual(self.git("rev-parse", "HEAD^"), published)
        self.assertEqual(self.git("show", "HEAD:later.md"), "Save this on the timer.")

    def test_vault_save_defaults_to_the_home_vault_from_another_repo(self) -> None:
        self.mark_first_save_published()
        home = self.vault.parent.parent
        other = home / "other"
        other.mkdir()
        _ = self.git("init", "-q", "-b", "main", repo=other)
        _ = self.git("commit", "--allow-empty", "-m", "Other fixture base", repo=other)
        _ = (other / "other.md").write_text("Keep this note untracked.\n")
        self.write("note.md", "Save this note.\n")

        with chdir(other), patch.object(Path, "home", return_value=home), redirect_stdout(io.StringIO()):
            self.assertEqual(vault_save.main([]), 0)

        self.assertEqual(self.git("show", "HEAD:note.md"), "Save this note.")
        self.assertEqual(self.git("status", "--short", repo=other), "?? other.md")

    def test_vault_save_selects_text_at_every_depth(self) -> None:
        self.mark_first_save_published()
        names = {"new/nested/note [x].MD", "new/nested/note\rline.txt", "new/nested/note\nline.txt",
                 "issues/question-one.md",
                 "change-review/list.md.backup-20261103T014920761519", "new/nested/Cargo.lock",
                 "new/page.CSS", "new/table.tsv", "new/fix.patch"}
        for name in names:
            self.write(name, "Save this text.\n")
        (self.vault / "remove.md").unlink()
        for outside in ("new/nested/note.md.backup-latest", "new/shot.png", "new/cache.pyc", "new/uv.lock",
                        "new/log.gz", "new/note.bak"):
            self.write(outside, "Outside the text rule.\n")
        code, output, errors = self.command()
        self.assertEqual(code, 0, errors)
        self.assertIn("Saved 10 paths", output)
        changed = self.git_output("diff", "--name-only", "-z", "HEAD^", "HEAD").split(b"\0")[:-1]
        self.assertEqual(set(map(os.fsdecode, changed)), names | {"remove.md"})

    def test_vault_save_names_at_most_one_batch_of_paths_in_each_git_call(self) -> None:
        self.mark_first_save_published()
        names = {f"notes/note {index}.md" for index in range(4)} | {"remove.md"}
        for name in names - {"remove.md"}:
            self.write(name, "Save this note.\n")
        (self.vault / "remove.md").unlink()
        base = self.git("rev-parse", "HEAD")
        sizes: list[int] = []
        with_paths = vault_save.with_paths

        def record(vault: Path, paths: list[str], *args: str, env: dict[str, str] | None = None) -> None:
            sizes.append(len(paths))
            with_paths(vault, paths, *args, env=env)

        with patch.object(vault_save, "PATH_BATCH", 2), patch.object(vault_save, "with_paths", side_effect=record):
            code, output, errors = self.command()
        self.assertEqual(code, 0, errors)
        self.assertEqual(sizes, [2, 2, 2, 2, 1])
        head = self.git("rev-parse", "HEAD")
        self.assertIn(f"Saved 5 paths in 3 commits ending at {head}.", output)
        self.assertEqual(self.git("log", "--format=%s", f"{base}..HEAD").splitlines(), [vault_save.SUBJECT] * 3)
        changed = self.git_output("diff", "--name-only", "-z", base, "HEAD").split(b"\0")[:-1]
        self.assertEqual(set(map(os.fsdecode, changed)), names)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_first_save_stages_each_batch_and_checks_every_blob(self) -> None:
        names = {f"notes/note {index}.md" for index in range(4)}
        for name in names:
            self.write(name, "Save this note.\n")
        (self.vault / "remove.md").unlink()
        adds: list[int] = []
        with_paths = vault_save.with_paths

        def record(vault: Path, paths: list[str], *args: str, env: dict[str, str] | None = None) -> None:
            if args[0] == "add":
                adds.append(len(paths))
            with_paths(vault, paths, *args, env=env)

        with patch.object(vault_save, "PATH_BATCH", 2), patch.object(vault_save, "with_paths", side_effect=record):
            digest = self.scan()
            self.assertEqual(adds, [2, 2, 1])
            code, _, errors = self.command("first-save", "commit", digest)
        self.assertEqual(code, 0, errors)
        self.assertEqual(adds, [2, 2, 1, 2, 2, 1])
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "main", repo=self.origin))
        self.assertEqual(self.git("diff", "--name-only", "HEAD"), "")
        self.assertEqual(self.git("ls-tree", "HEAD", "remove.md"), "")
        for name in names:
            self.assertEqual(self.git("show", f"HEAD:{name}"), "Save this note.")

    def test_vault_save_passes_fsync_on_the_commit_command(self) -> None:
        self.mark_first_save_published()
        self.write("note.md", "Save this note.\n")
        with patch.object(subprocess, "run", wraps=subprocess.run) as run:
            code, _, errors = self.command()
        self.assertEqual(code, 0, errors)
        self.assertIn(
            ["git", "-C", str(self.vault), "-c", "core.fsync=committed", "--literal-pathspecs",
             "commit", "--only", "-m", vault_save.SUBJECT, "--pathspec-from-file=-", "--pathspec-file-nul"],
            [call.args[0] for call in run.call_args_list],
        )

    def test_vault_save_honors_ignores_and_keeps_tracked_media(self) -> None:
        self.mark_first_save_published()
        for name in (".obsidian/settings.md", "new/.obsidian/state.json", "settings.local.json",
                     "bob/nested/shot.PNG", "outside/recording.mp4", "outside/vector.svg"):
            self.write(name, "An excluded fixture file.\n")
        self.write("new/.gitignore", "ignored.md\n")
        self.write("new/ignored.md", "Ignore this note.\n")
        self.write("bob/README.md", "Save this note.\n")
        vault_save.install_producer_media_rules(self.vault / "bob")
        self.write("ux/kept.png", "A local change to tracked media.\n")
        self.assertEqual(self.command()[0], 0)
        self.assertEqual(set(self.git("ls-tree", "-r", "--name-only", "HEAD").splitlines()),
                         {".gitignore", "remove.md", "ux/kept.png", "new/.gitignore", "bob/.gitignore", "bob/README.md"})
        self.assertEqual(self.git("status", "--short", "--", "ux/kept.png"), " M ux/kept.png")
        self.assertEqual(self.git("check-ignore", "bob/nested/shot.PNG"), "bob/nested/shot.PNG")

    def test_vault_save_keeps_generated_bytes(self) -> None:
        self.mark_first_save_published()
        files = ("machines/configuration/background jobs.md", "hana hierarchy.md", "agents/a.md", "agent sessions.md")
        for name in files:
            self.write(name, "date_modified: old\nGenerated text.\n")
        self.assertEqual(self.command()[0], 0)
        for name in files:
            self.write(name, "date_modified: new\nGenerated text.\n")
        self.assertEqual(self.command()[0], 0)
        for name in files:
            self.assertEqual(self.git("show", f"HEAD:{name}"), "date_modified: new\nGenerated text.")
            self.assertEqual((self.vault / name).read_bytes(), b"date_modified: new\nGenerated text.\n")

    def test_vault_save_serializes_writers(self) -> None:
        self.mark_first_save_published()
        self.write("agents/a.md", "New note.\n")
        head = self.git("rev-parse", "HEAD")
        lock_path = self.vault / ".git/main-push.lock"
        with lock_path.open("a") as lock, redirect_stderr(io.StringIO()) as errors:
            fcntl.flock(lock, fcntl.LOCK_EX)
            code, _, reason = self.command()
            self.assertEqual(code, 0)
            self.assertIn("vault lock is busy", reason)
            self.assertEqual(vault_commit.main(["--job", "fixture", str(self.vault / "agents/a.md")]), 0)
            self.assertIn("vault lock is busy", errors.getvalue())
            self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.command()[0], 0)
        self.assertEqual(self.git("show", "HEAD:agents/a.md"), "New note.")

    def test_vault_save_preserves_staged_changes(self) -> None:
        self.mark_first_save_published()
        self.write("reviewed.md", "Staged user content.\n")
        _ = self.git("add", "reviewed.md")
        self.write("reviewed.md", "Unstaged user content.\n")
        self.write("unrelated.md", "Pending vault text.\n")
        code, output, errors = self.command()
        self.assertEqual(code, 1, output)
        self.assertIn("the index has staged changes. 1 changed text files stay uncommitted.", errors)
        self.assertIn("Staged: reviewed.md", errors)
        self.assertEqual(self.git("show", ":reviewed.md"), "Staged user content.")
        self.assertEqual(self.git("show", "HEAD:unrelated.md"), "Pending vault text.")
        self.assertEqual(self.git("status", "--short"), "AM reviewed.md")

    def test_an_index_entry_older_than_head_fails_the_first_run_and_the_other_text_is_saved(self) -> None:
        # List 2584: the live index held a copy of one note older than HEAD, and the save reported ok for 6 days.
        self.mark_first_save_published()
        self.write("bob/synthesis.md", "Line one.\n")
        self.assertEqual(self.command()[0], 0)
        older = self.git("rev-parse", ":bob/synthesis.md")
        self.write("bob/synthesis.md", "Line one.\nLine two.\n")
        self.assertEqual(self.command()[0], 0)
        _ = self.git("update-index", "--cacheinfo", f"100644,{older},bob/synthesis.md")
        self.write("bob/synthesis.md", "Line one.\nLine two.\nLine three.\n")
        self.write("dwight/open.md", "Pending vault text.\n")
        code, output, errors = self.command()
        self.assertEqual(code, 1, output)
        self.assertIn("Staged: bob/synthesis.md", errors)
        self.assertEqual(self.git("show", "HEAD:dwight/open.md"), "Pending vault text.")
        self.assertEqual(self.git("rev-parse", ":bob/synthesis.md"), older)

    def test_a_write_during_the_commit_leaves_no_index_entry_older_than_head(self) -> None:
        self.mark_first_save_published()
        self.write("bob/synthesis.md", "Line one.\n")
        self.assertEqual(self.command()[0], 0)
        older = self.git("rev-parse", ":bob/synthesis.md")
        self.write("bob/synthesis.md", "Line one.\nLine two.\n")
        commit_paths = vault_save.with_paths

        def racing_commit(vault: Path, paths: list[str], *args: str, env: dict[str, str] | None = None) -> None:
            commit_paths(vault, paths, *args, env=env)
            if args[0] == "commit":
                # The real index keeps the bytes from before the write; the commit has the bytes after it.
                _ = self.git("update-index", "--cacheinfo", f"100644,{older},bob/synthesis.md")

        with patch.object(vault_save, "with_paths", racing_commit):
            code, output, errors = self.command()
        self.assertEqual(code, 0, errors)
        self.assertIn("Saved 1 paths", output)
        self.assertEqual(self.git("rev-parse", ":bob/synthesis.md"), self.git("rev-parse", "HEAD:bob/synthesis.md"))
        self.assertEqual(self.git("status", "--short"), "")

    def delete_before(self, step: str, *names: str) -> None:
        """Delete the files just before the first Git call of this step that names paths."""
        with_paths = vault_save.with_paths
        pending = set(names)

        def racing(vault: Path, paths: list[str], *args: str, env: dict[str, str] | None = None) -> None:
            if args[0] == step:
                for name in pending:
                    (self.vault / name).unlink()
                pending.clear()
            with_paths(vault, paths, *args, env=env)

        _ = self.enterContext(patch.object(vault_save, "with_paths", racing))

    def test_a_new_file_deleted_before_the_commit_leaves_no_index_entry(self) -> None:
        # List 5918: the commit had nothing to save, failed, and left the intent-to-add entry in the index.
        self.mark_first_save_published()
        self.write("other.md", "Another session marks this note.\n")
        _ = self.git("add", "--intent-to-add", "other.md")
        self.write("staged.md", "Another session stages this note.\n")
        _ = self.git("add", "staged.md")
        self.write("other.png", "This fixture is not text.\n")
        _ = self.git("add", "--intent-to-add", "other.png")
        (self.vault / "other.md").unlink()
        (self.vault / "staged.md").unlink()
        index = self.git("ls-files", "--stage")
        head = self.git("rev-parse", "HEAD")
        self.write("short.md", "Delete this note during the save.\n")
        self.delete_before("commit", "short.md")
        code, output, errors = self.command()
        self.assertEqual((code, output, errors), (0, "The vault has no text changes.\n", ""))
        self.assertEqual(self.git("ls-files", "--stage"), index)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)

    def test_a_new_file_deleted_before_the_commit_does_not_stop_the_other_text(self) -> None:
        self.mark_first_save_published()
        names = ("gone.md", "kept.md", "later.md")
        for size in (1, vault_save.PATH_BATCH):
            with self.subTest(batch=size), patch.object(vault_save, "PATH_BATCH", size):
                for name in names:
                    self.write(name, f"Batches of {size}.\n")
                self.write("remove.md", f"Changed text, batches of {size}.\n")
                self.delete_before("commit", "gone.md")
                code, output, errors = self.command()
                self.assertEqual(code, 0, errors)
                self.assertIn("Saved 3 paths", output)
                for name in ("kept.md", "later.md"):
                    self.assertEqual(self.git("show", f"HEAD:{name}"), f"Batches of {size}.")
                self.assertEqual(self.git("show", "HEAD:remove.md"), f"Changed text, batches of {size}.")
                self.assertEqual(self.git("ls-files", "gone.md"), "")
                self.assertEqual(self.git("status", "--porcelain"), "")

    def test_a_new_file_deleted_before_the_add_does_not_stop_the_other_text(self) -> None:
        self.mark_first_save_published()
        self.write("gone.md", "Delete this note during the save.\n")
        self.write("kept.md", "Save this note.\n")
        self.delete_before("add", "gone.md")
        code, output, errors = self.command()
        self.assertEqual(code, 0, errors)
        self.assertIn("Saved 1 paths", output)
        self.assertEqual(self.git("show", "HEAD:kept.md"), "Save this note.")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_a_failed_commit_leaves_no_intent_entry_and_the_next_run_saves(self) -> None:
        self.mark_first_save_published()
        hook = self.vault / ".git/hooks/pre-commit"
        hook.parent.mkdir(exist_ok=True)
        _ = hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o700)
        self.write("note.md", "Save this note.\n")
        code, _, errors = self.command()
        self.assertEqual(code, 1)
        self.assertIn("git commit failed", errors)
        self.assertEqual(self.git("status", "--porcelain"), "?? note.md")
        hook.unlink()
        self.assertEqual(self.command()[0], 0)
        self.assertEqual(self.git("show", "HEAD:note.md"), "Save this note.")

    def test_a_stop_on_two_runs_in_a_row_alerts_the_duty_holder_once(self) -> None:
        self.mark_first_save_published()
        self.write("reviewed.md", "Staged user content.\n")
        _ = self.git("add", "reviewed.md")
        recipient = duty_alert.Recipient(staff.StaffId("holder"))
        with (patch.object(duty_alert, "recipient", return_value=recipient) as lookup,
              patch.object(vault_save, "send_message") as send):
            self.assertEqual(self.command()[0], 1)
            send.assert_not_called()
            self.assertEqual(self.command()[0], 1)
            self.assertEqual(self.command()[0], 1)
        lookup.assert_called_once_with(staff.Duty.VAULT_SAVE_ALERTS)
        send.assert_called_once()
        address, sender, message = cast(tuple[str, str, str], send.call_args.args)
        self.assertEqual((address, sender), (recipient.address, "vault_save"))
        self.assertIn("Reason: the index has staged changes.", message)
        self.assertIn(f"git -C {self.vault} restore --staged -- <path>", message)
        self.assertTrue(message.endswith("\nreviewed.md"))
        _ = self.git("restore", "--staged", "--", "reviewed.md")
        code, output, errors = self.command()
        self.assertEqual(code, 0, errors)
        self.assertIn("Saved 1 paths", output)
        self.assertFalse((self.vault / ".git" / vault_save.STOP_STATE).exists())

    def test_vault_save_defers_during_bisect(self) -> None:
        self.mark_first_save_published()
        _ = self.git("bisect", "start", "--no-checkout")
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("branch", "--show-current"), "main")
        self.write("pending.md", "Keep this change pending.\n")
        code, output, errors = self.command()
        self.assertEqual(code, 1, output)
        self.assertIn("Vault save stopped: main is unavailable. 1 changed text files stay uncommitted.", errors)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)

    def test_vault_save_rejected_scan_leaves_index_and_objects_unchanged(self) -> None:
        self.write("bob/note.md", "Fixture text.\n")
        index = self.vault / ".git/index"
        manifest = self.vault / ".git/vault-save-manifest.json"
        original = index.read_bytes()
        list_objects = ("cat-file", "--batch-all-objects", "--batch-check=%(objectname)")
        objects = self.git(*list_objects)
        for failure, succeeded in (("Secret found.", []), ("Secret found.", [None]), ("Scan failed.", [None])):
            with self.subTest(failure=failure, succeeded=len(succeeded)):
                with patch.object(vault_save, "scan", side_effect=[*succeeded, vault_save.SaveError(failure)]) as scan:
                    code, _, errors = self.command("first-save", "scan")
                self.assertEqual(scan.call_count, len(succeeded) + 1)
                self.assertEqual(code, 1)
                self.assertIn(failure, errors)
                self.assertEqual(index.read_bytes(), original)
                self.assertEqual(self.git(*list_objects), objects)
                self.assertFalse(manifest.exists())
                self.assertFalse(manifest.with_name("vault-save-work").exists())

    def test_vault_save_scan_reports_redacted_finding_locations(self) -> None:
        value = uuid4().hex.upper()
        self.write("note.md", f"# Fixture\nfixture_label: {value}\n")
        file = "files/note.md"
        rules = ("fixture-rule", "second-rule")
        code, output, errors = self.scan_with_gitleaks_report("dir", [
            {"File": file, "StartLine": 2, "RuleID": rule}
            for rule in rules
        ])
        self.assertEqual(code, 1)
        self.assertTrue(output == "")
        fragments = (value[index:index + 2] for index in range(len(value) - 1))
        self.assertFalse(any(part in errors and part not in file and all(part not in rule for rule in rules)
                             for part in fragments))
        header, *findings = errors.splitlines()
        self.assertTrue(header.startswith("Vault save failed: Gitleaks found a potential secret."))
        self.assertTrue(findings == [f"{file}:2: {rule}" for rule in rules])

    def test_vault_save_scan_uses_metadata_only_template(self) -> None:
        file = "files/note\twith\na newline.md"
        self.write(file.removeprefix("files/"), "A fixture note.\n")
        code, output, errors = self.scan_with_gitleaks_report("dir", [
            {"File": file, "StartLine": 3, "RuleID": "fixture-rule"},
        ])
        self.assertEqual(code, 1)
        self.assertEqual(output, "")
        self.assertEqual(errors.splitlines()[1:], [f"{file!r}:3: fixture-rule"])

    def test_vault_save_scan_refuses_an_unreadable_report_after_a_clean_exit(self) -> None:
        self.write("note.md", "A fixture note.\n")
        row = json.dumps({"File": "files/note.md", "StartLine": 1, "RuleID": "fixture-rule"})
        report = row + "\nInvalid scanner output.\n"
        code, output, errors = self.scan_with_gitleaks_report("dir", report, findings_exit=False)
        self.assertEqual(code, 1)
        self.assertTrue(output == "")
        self.assertTrue(errors == "Vault save failed: " + vault_save.SCAN_REPORT_ERROR + "\n")

    def test_vault_save_scan_refusal_does_not_read_source_files(self) -> None:
        report = json.dumps({"File": "absent.md", "StartLine": 5, "RuleID": "fixture-rule"}).encode() + b"\n"
        result = subprocess.CompletedProcess([], vault_save.SCAN_FINDINGS_EXIT, report)
        with (patch.object(subprocess, "run", return_value=result) as scanner,
              patch.object(subprocess, "Popen") as process,
              patch.object(Path, "open") as open_path,
              patch("builtins.open") as open_file):
            with self.assertRaises(vault_save.SaveError) as refusal:
                vault_save.scan(self.vault, "git", ".")
        scanner.assert_called_once()
        process.assert_not_called()
        open_path.assert_not_called()
        open_file.assert_not_called()
        self.assertTrue(str(refusal.exception).splitlines()[-1] == "absent.md:5: fixture-rule")

    def test_vault_save_checks_first_push(self) -> None:
        origin = self.git("rev-parse", "origin/main")
        _ = self.git("config", "filter.fixture.clean", "sed '/^derived=/d'")
        self.write(".gitattributes", "bob/*.md filter=fixture\n")
        self.write("older.md", "A local older commit.\n")
        _ = self.git("add", ".gitattributes", "older.md")
        _ = self.git("commit", "-m", "Fixture outgoing commit")
        head = self.git("rev-parse", "HEAD")
        index = self.vault / ".git/index"
        manifest = self.vault / ".git/vault-save-manifest.json"
        work = manifest.with_name("vault-save-work")
        stale = work / "stopped-scan/snapshot/old.md"
        stale.parent.mkdir(parents=True)
        _ = stale.write_text("An old copy.\n", encoding="utf-8")
        original = index.read_bytes()
        self.write("bob/note.md", "derived=old\nReviewed content.\n")
        self.write("bob/second.md", "derived=2\nSecond\n\nnote.\n")
        self.write("bob/empty.md", "derived=only\n")
        (self.vault / "remove.md").unlink()
        calls: list[tuple[Path, tuple[str, ...]]] = []

        def scan(folder: Path, *args: str) -> None:
            calls.append((folder, args))
            if args[0] == "dir":
                self.assertEqual((folder / "files/bob/note.md").read_bytes(), b"derived=old\nReviewed content.\n")
                self.assertEqual((folder / "blobs/bob/note.md").read_bytes(), b"Reviewed content.\n")
                self.assertEqual((folder / "blobs/bob/second.md").read_bytes(), b"Second\n\nnote.\n")
                self.assertEqual((folder / "blobs/bob/empty.md").read_bytes(), b"")
                self.assertEqual(folder.parent.parent, work)
                self.assertFalse(stale.exists())
            self.assertEqual(index.read_bytes(), original)
            self.assertFalse(manifest.exists())

        with patch.object(vault_save, "scan", side_effect=scan):
            code, output, errors = self.command("first-save", "scan")
        self.assertEqual(code, 0, errors)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1], ("dir", "."))
        self.assertFalse(work.exists())
        self.assertEqual(calls[1], (self.vault, ("git", f"--log-opts=--diff-merges=first-parent {origin}..{head}", ".")))
        self.assertEqual(index.read_bytes(), original)
        digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
        self.assertIn("Scanned 5 paths.", output)
        self.assertIn(f"Manifest {manifest}", output)
        self.assertIn(f"Manifest hash {digest}", output)
        self.assertEqual(self.command("first-save", "commit", "0" * 64)[0], 1)
        list_objects = ("cat-file", "--batch-all-objects", "--batch-check=%(objectname)")
        objects = self.git(*list_objects)
        _ = self.git("config", "filter.fixture.clean", "cat")
        code, _, errors = self.command("first-save", "commit", digest)
        self.assertEqual(code, 1)
        self.assertIn("staged entry for 'bob/empty.md' differs", errors)
        self.assertEqual(index.read_bytes(), original)
        self.assertEqual(self.git(*list_objects), objects)
        self.assertFalse((self.vault / "remove.md").exists())
        self.assertEqual((self.vault / "bob/note.md").read_bytes(), b"derived=old\nReviewed content.\n")
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("rev-parse", "main", repo=self.origin), origin)
        _ = self.git("config", "filter.fixture.clean", "sed '/^derived=/d'")
        self.write("bob/note.md", "derived=new\nReviewed content.\n")
        code, _, errors = self.command("first-save", "commit", digest)
        self.assertEqual(code, 1)
        self.assertIn("changed after the scan", errors)
        self.assertEqual(index.read_bytes(), original)
        self.write("bob/note.md", "derived=old\nReviewed content.\n")
        _ = self.git("config", "core.filemode", "true")
        (self.vault / "bob/note.md").chmod(0o755)
        code, _, errors = self.command("first-save", "commit", digest)
        self.assertEqual(code, 1)
        self.assertIn("mode or deletion for 'bob/note.md' differs", errors)
        self.assertEqual(index.read_bytes(), original)
        _ = self.git("config", "core.filemode", "false")
        code, _, errors = self.command("first-save", "commit", digest)
        self.assertEqual(code, 0, errors)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "main", repo=self.origin))
        self.assertEqual(self.git("show", "HEAD:bob/note.md"), "Reviewed content.")
        self.assertEqual(self.git_output("show", "HEAD:bob/second.md"), b"Second\n\nnote.\n")
        self.assertEqual(self.git_output("show", "HEAD:bob/empty.md"), b"")
        self.assertEqual(self.git("ls-tree", "HEAD", "remove.md"), "")
        self.assertEqual(self.git("diff", "--name-only", "HEAD"), "")
        self.assertEqual(self.git("ls-files", "--others", "--exclude-standard"), "")
        self.assertFalse(manifest.exists())

    def interrupt_before_index_sync(self, digest: str) -> tuple[int, str, str]:
        with patch.object(vault_save, "update_index", side_effect=vault_save.SaveError("Stop before index sync.")):
            return self.command("first-save", "commit", digest)

    def test_vault_save_retries_after_moving_main(self) -> None:
        name = "save\twith\nspaces.md"
        self.write(name, "First save.\n")
        digest = self.scan()
        base = self.git("rev-parse", "HEAD")
        manifest = self.vault / ".git/vault-save-manifest.json"
        state = manifest.with_suffix(".state")
        reviewed = manifest.read_bytes()
        code, _, errors = self.interrupt_before_index_sync(digest)
        self.assertEqual(code, 1)
        self.assertIn("Stop before index sync.", errors)
        commit = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("rev-parse", "HEAD^"), base)
        self.assertEqual(state.read_text().splitlines(), [digest, commit])
        self.assertEqual(self.git("rev-parse", "main", repo=self.origin), base)
        self.assertEqual(self.git("show", f"HEAD:{name}"), "First save.")
        self.assertEqual(self.git_output("diff", "--cached", "--name-only", "-z"), os.fsencode(name) + b"\0")
        code, output, errors = self.command()
        self.assertEqual(code, 0, errors)
        self.assertEqual(output, "Vault save waits for the reviewed first save.\n")
        with patch.object(vault_save, "scan") as scan:
            code, _, errors = self.command("first-save", "scan")
        self.assertEqual(code, 1)
        self.assertIn("index has staged changes", errors)
        scan.assert_not_called()
        self.assertEqual(manifest.read_bytes(), reviewed)
        self.assertEqual(state.read_text().splitlines(), [digest, commit])
        self.write("job.md", "A later job commit.\n")
        _ = self.git("add", "job.md")
        _ = self.git("commit", "--only", "-m", "Save a job note", "--", "job.md")
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("rev-parse", "HEAD^"), commit)
        self.write(name, "An edit after the commit.\n")
        with patch.object(vault_save, "create_reviewed_commit") as create:
            code, _, errors = self.command("first-save", "commit", digest)
        self.assertEqual(code, 0, errors)
        create.assert_not_called()
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("rev-parse", "main", repo=self.origin), commit)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        self.assertEqual(self.git("show", f":{name}"), "First save.")
        self.assertEqual((self.vault / name).read_text(), "An edit after the commit.\n")
        self.assertFalse(manifest.exists())
        self.assertFalse(state.exists())

    def test_vault_save_recovery_refuses_changed_manifest_paths(self) -> None:
        self.write("save.md", "First save.\n")
        digest = self.scan()
        origin = self.git("rev-parse", "HEAD")
        self.assertEqual(self.interrupt_before_index_sync(digest)[0], 1)
        self.write("save.md", "An edit in a later commit.\n")
        _ = self.git("add", "save.md")
        _ = self.git("commit", "-m", "Edit the reviewed note")
        with patch.object(vault_save, "update_index") as sync:
            code, _, errors = self.command("first-save", "commit", digest)
        self.assertEqual(code, 1)
        self.assertIn("'save.md' changed in local main", errors)
        sync.assert_not_called()
        self.assertEqual(self.git("rev-parse", "main", repo=self.origin), origin)
        self.assertTrue((self.vault / ".git/vault-save-manifest.state").exists())

    def test_vault_save_retry_preserves_staged_descendant(self) -> None:
        (self.vault / "remove.md").unlink()
        digest = self.scan()
        with patch.object(land_main, "land", side_effect=land_main.LandError("No push.")):
            code, _, errors = self.command("first-save", "commit", digest)
        self.assertEqual(code, 1)
        self.assertIn("No push.", errors)
        commit = self.git("rev-parse", "HEAD")
        name = "remove.md/new.md"
        self.write(name, "Staged after the first save.\n")
        _ = self.git("add", name)
        self.write("job.md", "A later job commit.\n")
        _ = self.git("add", "job.md")
        _ = self.git("commit", "--only", "-m", "Save a job note", "--", "job.md")

        code, _, errors = self.command("first-save", "commit", digest)
        self.assertEqual(code, 0, errors)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), name)
        self.assertEqual(self.git("show", f":{name}"), "Staged after the first save.")
        self.assertEqual(self.git("rev-parse", "main", repo=self.origin), commit)

    def test_vault_save_retries_when_main_returns_to_the_scanned_parent(self) -> None:
        self.write("save.md", "First save.\n")
        digest = self.scan()
        scanned = self.git("rev-parse", "HEAD")
        code, _, errors = self.interrupt_before_index_sync(digest)
        self.assertEqual(code, 1)
        self.assertIn("Stop before index sync.", errors)
        commit = self.git("rev-parse", "HEAD")
        state = self.vault / ".git/vault-save-manifest.state"
        self.assertEqual(state.read_text().splitlines(), [digest, commit])
        _ = self.git("update-ref", "refs/heads/main", scanned, commit)

        with patch.object(vault_save, "create_reviewed_commit") as create:
            code, _, errors = self.command("first-save", "commit", digest)
        self.assertEqual(code, 0, errors)
        create.assert_not_called()
        self.assertEqual(self.git("rev-parse", "HEAD"), commit)
        self.assertEqual(self.git("rev-parse", "main", repo=self.origin), commit)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")
        self.assertFalse(state.exists())

    def test_vault_save_preserves_a_concurrent_git_add(self) -> None:
        self.write("save.md", "First save.\n")
        digest = self.scan()
        checked = vault_save.checked

        def add_before_ref_update(vault: Path, *args: str, env: dict[str, str] | None = None) -> str:
            if args[:2] == ("update-ref", "refs/heads/main"):
                self.write("later.md", "Staged separately.\n")
                _ = self.git("add", "later.md")
                self.write("later.md", "Unstaged edit.\n")
            return checked(vault, *args, env=env)

        with patch.object(vault_save, "checked", side_effect=add_before_ref_update):
            code, _, errors = self.command("first-save", "commit", digest)
        self.assertEqual(code, 0, errors)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "main", repo=self.origin))
        self.assertEqual(self.git("diff", "--name-only", "HEAD^", "HEAD"), "save.md")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "later.md")
        self.assertEqual(self.git("show", ":later.md"), "Staged separately.")
        self.assertEqual((self.vault / "later.md").read_text(), "Unstaged edit.\n")

    def test_first_save_reports_the_recovery_command_for_a_failed_hook(self) -> None:
        self.write("save.md", "First save.\n")
        self.write(".claude/config/post_push.sh", "exit 9\n")
        digest = self.scan()

        code, _, errors = self.command("first-save", "commit", digest)

        self.assertEqual(code, 0, errors)
        commit = self.git("rev-parse", "HEAD")
        self.assertEqual(self.git("rev-parse", "main", repo=self.origin), commit)
        self.assertIn("post-push hook: failed (exit 9); rerun:", errors)
        self.assertIn(f"LANDED_SHA={commit}", errors)

    def test_hanadocs_push_retries(self) -> None:
        self.write("save.md", "First save.\n")
        digest = self.scan()
        hook = self.origin / "hooks/pre-receive"
        _ = hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o700)
        self.assertEqual(self.command("first-save", "commit", digest)[0], 1)
        head = self.git("rev-parse", "HEAD")
        self.assertNotEqual(head, self.git("rev-parse", "main", repo=self.origin))
        self.write("pending.md", "Wait for publication.\n")
        self.assertEqual(self.command(), (0, "Vault save waits for the reviewed first save.\n", ""))
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        # Verify recovery when the state file is missing.
        (self.vault / ".git/vault-save-manifest.state").unlink()
        hook.unlink()
        code, _, errors = self.command("first-save", "commit", digest)
        self.assertEqual(code, 0, errors)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("rev-parse", "main", repo=self.origin), head)
        self.assertEqual(self.git("show-ref", "--hash", "--verify", vault_save.FIRST_SAVE_REF), head)

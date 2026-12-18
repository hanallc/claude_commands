"""Interrupted conversion and runner ownership recover without real skills."""
from __future__ import annotations

from contextlib import redirect_stdout
import io
import sys
from pathlib import Path
from unittest import mock

from scripts.claude_to_codex import sync
from scripts.lib.rerun_test_support import SCRIPTS, ScriptRepositoryTestCase


class SyncRerunTests(ScriptRepositoryTestCase):
    def test_inherited_account_changes_neither_default_skills_nor_private_destination(self) -> None:
        inherited = self.home / "inherited-account"
        self.environment["CODEX_HOME"] = str(inherited)
        _ = self.write(self.home / ".claude/commands/example.md", "# Example\n\nRead the brief.\n")
        private = self.home / "private-account"
        for flags, home in (([], self.home / ".codex"), (["--codex-home", str(private)], private)):
            with self.subTest(flags=flags):
                result = self.run_in_repo(sys.executable, str(Path(sync.__file__)), "--force", *flags)
                self.assertEqual(result.returncode, 0, result.stderr)
                skill = home / "skills/generated-from-claude/example/SKILL.md"
                self.assertIn("Read the brief.", skill.read_text())
                self.assertFalse(inherited.exists())

    def test_private_conversion_refuses_live_homes(self) -> None:
        _ = self.write(self.home / ".claude/commands/example.md", "# Example\n\nRead the brief.\n")
        login = self.root / "login"
        driver = """
import pwd, runpy, sys
from types import SimpleNamespace

login_home = sys.argv.pop(1)
script = sys.argv.pop(1)
pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=login_home)
runpy.run_path(script, run_name="__main__")
"""
        login.mkdir()
        actual = self.root / "numbered-account"
        actual.mkdir()
        alias = login / ".codex42"
        alias.symlink_to(actual, target_is_directory=True)
        for account in (self.home / ".codex", login / ".codex", alias):
            with self.subTest(account=account):
                skill = self.write(account / "skills/generated-from-claude/example/SKILL.md", "Existing format\n")
                result = self.run_in_repo(sys.executable, "-c", driver, str(login), str(Path(sync.__file__)),
                                          "--codex-home", str(account), "--force")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("cannot use a live account home", result.stderr)
                self.assertEqual(skill.read_text(), "Existing format\n")

    def test_private_check_compares_source_imports_arguments_opening_and_tools(self) -> None:
        source = self.home / ".claude/commands/example.md"
        references = (
            ("Use `Agent` with `$ARGUMENTS`.", "Use `Codex sub-agent` with `$ARGUMENTS`.", "Agent"),
            ("Use the Read tool on the brief.", "Use the `sed` tool on the brief.", "Read"),
            ("Apply with Edit on approval.", "Apply with `apply_patch` on approval.", "Edit"),
            ("Use Edit/Write.", "Use `apply_patch`/`apply_patch`.", "Edit, Write"),
            ("Run the Bash, Read and Write tools.", "Run the `exec_command`, `sed` and `apply_patch` tools.",
             "Bash, Read, Write"),
            ("Open via Read or Bash.", "Open via `sed` or `exec_command`.", "Bash, Read"),
        )
        prose = "Read the brief, then write the reply."
        _ = self.write(source, "---\nargument-hint: <role>\n---\n# Example\n@brief.md\n" +
                       "\n".join([*(original for original, _, _ in references), prose, ""]))
        account = self.home / "private"
        arguments = [sys.executable, str(Path(sync.__file__)), "--codex-home", str(account)]
        result = self.run_in_repo(*arguments)
        self.assertEqual(result.returncode, 0, result.stderr)
        skill = account / "skills/generated-from-claude/example/SKILL.md"
        original = skill.read_text()
        self.assertIn("Use `Codex sub-agent` with `$ARGUMENTS`.", original)
        self.assertIn("Use the `sed` tool on the brief.", original)
        self.assertIn(prose, original)
        result = self.run_in_repo(*arguments, "--check")
        self.assertEqual(result.returncode, 0, result.stderr)
        for old, new, diagnostic in (
            ("@brief.md", "@other.md", "instructions or imports differ"),
            ("Argument form `<role>`.", "Argument form `<flag>`.", "incorrect argument form"),
            ("Follow the command's rules for missing arguments.", "", "missing instruction"),
            ("`Codex sub-agent`", "`Agent`", "Claude-only tools: Agent"),
            ("`sed` tool", "Read tool", "Claude-only tools: Read"),
            *((translated, command, f"Claude-only tools: {names}") for command, translated, names in references[2:]),
            ("Use `apply_patch`/`apply_patch`.", "Use `apply_patch`/Write.", "Claude-only tools: Write"),
        ):
            with self.subTest(diagnostic=diagnostic):
                _ = skill.write_text(original.replace(old, new))
                result = self.run_in_repo(*arguments, "--check")
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(diagnostic, result.stderr)
        _ = source.write_text(source.read_text() + "Use Glob or Read.\n")
        _ = skill.write_text(original)
        result = self.run_in_repo(*arguments, "--check")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("no Codex tool for Glob", result.stderr)

    def test_a_skill_directory_without_its_file_is_completed_on_rerun_without_force(self) -> None:
        source = self.home / "commands"
        _ = self.write(source / "example.md", "# Example\n\nDo one thing.\n")
        destination = self.home / "skills"
        arguments = ["sync.py", "--source", str(source), "--dest", str(destination)]
        with mock.patch.object(sys, "argv", arguments), redirect_stdout(io.StringIO()):
            with mock.patch.object(sync, "atomic_write_text", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    _ = sync.main()
            skill = destination / "example" / "SKILL.md"
            self.assertTrue(skill.parent.is_dir())
            self.assertFalse(skill.exists())
            self.assertEqual(sync.main(), 0)
            self.assertIn("Example", skill.read_text())
            before = skill.read_bytes()
            self.assertEqual(sync.main(), 0)
            self.assertEqual(skill.read_bytes(), before)

    def test_a_sync_runner_killed_after_lock_acquisition_does_not_block_a_rerun(self) -> None:
        source = self.home / ".claude/commands"
        source.mkdir(parents=True)
        log_dir = self.root / "sync-state"
        copy = self.root / "sync-scripts/run_sync.sh"
        content = (SCRIPTS / "claude_to_codex/run_sync.sh").read_text()
        content = content.replace('PY="$SCRIPT_DIR/../lib/py"', f'PY="{sys.executable}"')
        content = content.replace('LOG_DIR="/tmp/claude-to-codex-sync"', f'LOG_DIR="{log_dir}"')
        content = content.replace('"$SCRIPT_DIR/../prioritize/runner_lock.py"', f'"{SCRIPTS / "prioritize/runner_lock.py"}"')
        content = content.replace('log "starting sync run"', '''if [[ ! -e "$LOG_DIR/stopped" ]]; then
    touch "$LOG_DIR/stopped"
    kill -KILL "$$"
fi
log "starting sync run"''')
        _ = self.write(copy, content)
        _ = self.write(copy.with_name("sync.py"), f'from pathlib import Path\nPath({str(log_dir / "converted")!r}).touch()\n')
        _ = self.stub("sleep", "pass\n")
        # A leftover directory from the old implementation has no authority.
        (log_dir / "lock").mkdir(parents=True)
        stopped = self.run_in_repo("bash", str(copy))
        self.assertNotEqual(stopped.returncode, 0)
        self.assertFalse((log_dir / "converted").exists())
        self.assertIn("started=", (log_dir / "runner.lock").read_text())
        finished = self.run_in_repo("bash", str(copy))
        self.assertEqual(finished.returncode, 0, finished.stderr)
        self.assertTrue((log_dir / "converted").exists())
        self.assertTrue((log_dir / "last-status").read_text().startswith("ok "))

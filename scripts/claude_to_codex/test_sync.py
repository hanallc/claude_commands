"""Interrupted conversion and runner ownership recover without real skills."""
from __future__ import annotations

from contextlib import redirect_stdout
import io
import sys
from pathlib import Path
from unittest import mock

from scripts.claude_to_codex import sync
from scripts.lib.rerun_test_support import SCRIPTS, ScriptRepositoryTestCase
from scripts.lint.memory_test_support import write_config_fixture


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

    def runner_copy(self, trim_log: Path = SCRIPTS / "lib/trim_log.py") -> tuple[Path, str]:
        """Give the path and the text of a runner that uses the real lock and a stub sync program."""
        (self.home / ".claude/commands").mkdir(parents=True)
        copy = self.root / "sync-scripts/run_sync.sh"
        content = (SCRIPTS / "claude_to_codex/run_sync.sh").read_text()
        for original, replacement in (
            ('PY="$SCRIPT_DIR/../lib/py"', f'PY="{sys.executable}"'),
            ('"$SCRIPT_DIR/../prioritize/runner_lock.py"', f'"{SCRIPTS / "prioritize/runner_lock.py"}"'),
            ('TRIM_LOG_TOOL="$SCRIPT_DIR/../lib/trim_log.py"', f'TRIM_LOG_TOOL="{trim_log}"'),
        ):
            self.assertIn(original, content)
            content = content.replace(original, replacement)
        _ = self.write(copy.with_name("sync.py"),
                       f'from pathlib import Path\nPath({str(self.log_dir / "converted")!r}).touch()\n')
        _ = self.stub("sleep", "pass\n")
        return copy, content

    @property
    def log_dir(self) -> Path:
        return self.home / ".local/state/claude-to-codex-sync"

    def test_setup_and_a_run_in_a_plain_home_keep_their_state_in_the_state_folder(self) -> None:
        del self.environment["XDG_STATE_HOME"]
        _ = self.stub("launchctl", "pass\n")
        setup = self.script("claude_to_codex/setup.sh")
        self.assertEqual(setup.returncode, 0, setup.stderr)
        self.assertEqual(list(self.log_dir.iterdir()), [])
        result = self.run_in_repo("bash", str(self.write(*self.runner_copy())))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({path.name for path in self.log_dir.iterdir()},
                         {"converted", "events.log", "last-status", "runner.lock"})

    def test_a_run_trims_a_large_event_log_before_its_first_line(self) -> None:
        config = self.root / "config"
        _ = write_config_fixture(config / "watcher_logs.conf", "events_log_max_mib=1\n")
        self.environment["CONF_DIR"] = str(config)
        log = self.write(self.log_dir / "events.log", "old line\n" * 200_000)
        result = self.run_in_repo("bash", str(self.write(*self.runner_copy())))
        self.assertEqual(result.returncode, 0, result.stderr)
        text = log.read_text()
        self.assertLess(len(text), 600_000)
        self.assertTrue(text.startswith("old line\n"))
        self.assertIn("sync run finished", text)
        self.assertNotIn("trim failed", text)

    def test_a_failed_trim_writes_one_warning_and_the_sync_completes(self) -> None:
        broken = self.write(self.root / "broken_trim.py", 'raise SystemExit("first line\\nno limit")\n')
        result = self.run_in_repo("bash", str(self.write(*self.runner_copy(broken))))
        self.assertEqual(result.returncode, 0, result.stderr)
        text = (self.log_dir / "events.log").read_text()
        self.assertEqual(text.count("warning: event log trim failed: no limit\n"), 1)
        self.assertNotIn("first line", text)
        self.assertIn("sync run finished", text)

    def test_a_sync_runner_killed_after_lock_acquisition_does_not_block_a_rerun(self) -> None:
        log_dir = self.log_dir
        copy, content = self.runner_copy()
        content = content.replace('log "starting sync run"', '''if [[ ! -e "$LOG_DIR/stopped" ]]; then
    touch "$LOG_DIR/stopped"
    kill -KILL "$$"
fi
log "starting sync run"''')
        _ = self.write(copy, content)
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

from __future__ import annotations

from scripts.lib.process_supervisor import launch as launch_process

import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import final, override

from scripts.lib.process_group import send_process_group
from scripts.lib.rerun_test_support import ScriptRepositoryTestCase
from scripts.prioritize.tests.test_renumber import GOALS, issue_text
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lint.memory_test_support import write_config_fixture

PRIORITIZE_DIR = Path(__file__).parents[1]
RUN_WATCHER = PRIORITIZE_DIR / "run_watcher.sh"
RUNNER_LOCK = PRIORITIZE_DIR / "runner_lock.py"
BUSY_EXIT = 75
# The real filter, wired the way the vault wires it. Pointing these at stubs
# would leave the interesting part -- whether git's own stat comparison goes
# quiet -- untested.
STRIP_GENERATED = PRIORITIZE_DIR / "strip_generated.py"
PY_SHIM = PRIORITIZE_DIR.parent / "lib" / "py"


@final
class WatcherFixture:
    def __init__(self, home: Path) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.issues = self.root / "issues"
        self.issues.mkdir()
        self.goals = self.root / "prioritization goals.md"
        _ = self.goals.write_text("# Goals\n", encoding="utf-8")
        self.cache = self.root / "cache"
        self.state = home / ".local/state/hanadocs-prioritize"
        self.snapshot = self.root / "snapshot.py"
        self.renumber = self.root / "renumber.py"
        self.signature = self.root / "watch_signature.py"
        self.watcher = self.root / "run_watcher.sh"
        self.owner_release = self.root / "release-owner"
        self.failing_owner = self.root / "failing_owner.py"
        self.trim_log = PRIORITIZE_DIR.parent / "lib/trim_log.py"

        _ = self.snapshot.write_text(
            """#!/usr/bin/env python3
import argparse

parser = argparse.ArgumentParser()
parser.add_argument(\"--output\", required=True)
parser.add_argument(\"--require-complete\", action=\"store_true\")
args = parser.parse_args()
with open(args.output, \"w\", encoding=\"utf-8\") as output:
    output.write('{\"schema\":1}\\n')
""",
            encoding="utf-8",
        )
        _ = self.renumber.write_text(
            """#!/usr/bin/env python3
raise SystemExit(0)
""",
            encoding="utf-8",
        )
        _ = self.signature.write_text(
            """#!/usr/bin/env python3
print(\"stable-signature\")
""",
            encoding="utf-8",
        )

        _ = self.failing_owner.write_text(
            """#!/usr/bin/env python3
import sys
import time
from pathlib import Path

release = Path(sys.argv[1])
while not release.exists():
    time.sleep(0.01)
raise SystemExit(2)
""",
            encoding="utf-8",
        )

        content = RUN_WATCHER.read_text(encoding="utf-8")
        replacements = {
            'PY="${BASH_SOURCE[0]%/*}/../lib/py"': f'PY="{PY_SHIM}"',
            'WRITER_LOCK_TOOL="$HOME/.claude/scripts/prioritize/writer_lock.py"': f'WRITER_LOCK_TOOL="{PRIORITIZE_DIR / "writer_lock.py"}"',
            'RUNNER_LOCK_TOOL="$HOME/.claude/scripts/prioritize/runner_lock.py"': f'RUNNER_LOCK_TOOL="{RUNNER_LOCK}"',
            'SNAPSHOT_TOOL="$HOME/.claude/scripts/prioritize/snapshot.py"': (
                f'SNAPSHOT_TOOL="{self.snapshot}"'
            ),
            'RENUMBER_TOOL="$HOME/.claude/scripts/prioritize/renumber.py"': (
                f'RENUMBER_TOOL="{self.renumber}"'
            ),
            'SIGNATURE_TOOL="$HOME/.claude/scripts/prioritize/watch_signature.py"': (
                f'SIGNATURE_TOOL="{self.signature}"'
            ),
            'ISSUES_DIR="$HOME/rust/hanadocs/issues"': (
                f'ISSUES_DIR="{self.issues}"'
            ),
            'GOALS_FILE="$HOME/rust/hanadocs/prioritization goals.md"': (
                f'GOALS_FILE="{self.goals}"'
            ),
            # Without this the fixture would aim the post-rank index refresh at
            # the real vault, so running the suite would reach outside its
            # temporary directory and rewrite a live .git/index.
            'VAULT_DIR="$HOME/rust/hanadocs"': f'VAULT_DIR="{self.root}"',
            'CACHE_DIR="${XDG_CACHE_HOME:-$HOME/$([ "$(uname -s)" = Darwin ] && echo Library/Caches || echo .cache)}/hanadocs-prioritize"': (
                f'CACHE_DIR="{self.cache}"'
            ),
            'TRIM_LOG_TOOL="$HOME/.claude/scripts/lib/trim_log.py"': f'TRIM_LOG_TOOL="{self.trim_log}"',
            'DEBOUNCE_SECONDS="0.25"': 'DEBOUNCE_SECONDS="0.01"',
            'POLL_SECONDS="0.5"': 'POLL_SECONDS="0.02"',
            'ERROR_RETRY_SECONDS="5"': 'ERROR_RETRY_SECONDS="0.05"',
            'CONCURRENT_RETRY_SECONDS="0.25"': (
                'CONCURRENT_RETRY_SECONDS="0.01"'
            ),
        }
        for original, replacement in replacements.items():
            if original not in content:
                raise AssertionError(f"watcher fixture could not replace: {original}")
            content = content.replace(original, replacement)
        _ = self.watcher.write_text(content, encoding="utf-8")
        self.watcher.chmod(0o700)

    @property
    def runner_lock_path(self) -> Path:
        return self.state / "runner.lock"

    @property
    def event_log(self) -> Path:
        return self.state / "events.log"

    @property
    def last_status(self) -> Path:
        return self.state / "last-status"

    def wait_for_runner_lock(self, owner: subprocess.Popen[bytes]) -> None:
        # A status probe takes the lock for a moment. An owner whose one attempt meets a probe exits busy,
        # so wait for the owner line that runner_lock writes after its flock: a read takes no lock.
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        while time.monotonic() < deadline:
            if (returncode := owner.poll()) is not None:
                raise AssertionError(f"runner lock owner exited {returncode} before it held the test lock")
            try:
                owner_line = self.runner_lock_path.read_text(encoding="ascii")
            except FileNotFoundError:
                owner_line = ""
            if not owner_line.startswith("pid="):
                time.sleep(0.01)
                continue
            result = subprocess.run(
                [
                    str(PY_SHIM),
                    str(RUNNER_LOCK),
                    "status",
                    str(self.runner_lock_path),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            if result.returncode == 1 and result.stdout.strip() == "held":
                return
            time.sleep(0.01)
        raise AssertionError("runner lock owner did not acquire the test lock")

    def close(self) -> None:
        self.temporary.cleanup()


class RunWatcherTests(ScriptRepositoryTestCase):
    fixture: WatcherFixture  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        super().setUp()
        self.fixture = WatcherFixture(self.home)

    @override
    def tearDown(self) -> None:
        self.fixture.close()

    def _start_lock_owner(self, command: list[str]) -> subprocess.Popen[bytes]:
        owner = subprocess.Popen(
            [
                str(PY_SHIM),
                str(RUNNER_LOCK),
                "run",
                str(self.fixture.runner_lock_path),
                *command,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.fixture.wait_for_runner_lock(owner)
        return owner

    def test_busy_one_shot_returns_retryable_status(self) -> None:
        # The owner holds the lock until the release file exists, so a slow watcher start still meets it.
        owner = self._start_lock_owner(
            [sys.executable, str(self.fixture.failing_owner), str(self.fixture.owner_release)]
        )
        try:
            result = self.run_in_repo("bash", str(self.fixture.watcher))
            self.assertEqual(result.returncode, BUSY_EXIT)
            self.assertTrue((self.fixture.state / "pending").exists())
        finally:
            _ = self.fixture.owner_release.write_text("release\n", encoding="utf-8")
            _ = owner.wait(timeout=TEST_HANG_GUARD_SECS)

    def test_daemon_retries_after_busy_owner_fails(self) -> None:
        owner = self._start_lock_owner(
            [
                sys.executable,
                str(self.fixture.failing_owner),
                str(self.fixture.owner_release),
            ]
        )
        daemon = self.enterContext(launch_process(
            ["bash", str(self.fixture.watcher), "--daemon"],
            env=self.environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ))
        try:
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            log = ""
            while time.monotonic() < deadline:
                if self.fixture.event_log.exists():
                    log = self.fixture.event_log.read_text(encoding="utf-8")
                if "detected change was not ranked exit=75" in log:
                    break
                time.sleep(0.02)
            else:
                self.fail(
                    "daemon did not observe the confirmed busy runner lock; "
                    + f"log={log!r}"
                )

            _ = self.fixture.owner_release.write_text("release\n", encoding="utf-8")
            self.assertEqual(owner.wait(timeout=TEST_HANG_GUARD_SECS), 2)

            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            status = ""
            while time.monotonic() < deadline:
                log = self.fixture.event_log.read_text(encoding="utf-8")
                if self.fixture.last_status.exists():
                    status = self.fixture.last_status.read_text(encoding="utf-8")
                if status.startswith("ok ") and "renumber completed, validated" in log:
                    break
                time.sleep(0.02)
            else:
                self.fail(
                    "daemon did not retry after the failing owner released the lock; "
                    + f"status={status!r} log={log!r}"
                )

            self.assertIn("renumber completed, validated", log)
            self.assertLess(
                log.index("detected change was not ranked exit=75"),
                log.index("renumber completed, validated"),
            )
        finally:
            if owner.poll() is None:
                owner.terminate()
                _ = owner.wait(timeout=TEST_HANG_GUARD_SECS)
            if daemon.poll() is None:
                send_process_group(daemon.pid, signal.SIGTERM)
                _ = daemon.wait(timeout=TEST_HANG_GUARD_SECS)

    def test_daemon_absorbs_its_own_canonical_rank_writes(self) -> None:
        issue = self.fixture.issues / "issue.md"
        _ = issue.write_text("source\n", encoding="utf-8")
        invocation_log = self.fixture.root / "renumber-invocations"
        _ = self.fixture.signature.write_text(
            f'''#!/usr/bin/env python3
import hashlib
from pathlib import Path

issue = Path({str(issue)!r})
print(hashlib.sha256(issue.read_bytes()).hexdigest())
''',
            encoding="utf-8",
        )
        _ = self.fixture.renumber.write_text(
            f'''#!/usr/bin/env python3
import sys
from pathlib import Path

issue = Path({str(issue)!r})
log = Path({str(invocation_log)!r})
with log.open("a", encoding="utf-8") as output:
    output.write(" ".join(sys.argv[1:]) + "\\n")
if "--apply" in sys.argv:
    issue.write_text("source with generated rank\\n", encoding="utf-8")
raise SystemExit(0)
''',
            encoding="utf-8",
        )

        daemon = self.enterContext(launch_process(
            ["bash", str(self.fixture.watcher), "--daemon"],
            env=self.environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ))
        try:
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            log = ""
            while time.monotonic() < deadline:
                if self.fixture.event_log.exists():
                    log = self.fixture.event_log.read_text(encoding="utf-8")
                if "ranking writes changed file signatures" in log:
                    break
                time.sleep(0.02)
            else:
                self.fail(f"daemon did not absorb its own rank write; log={log!r}")

            time.sleep(0.15)
            invocations = invocation_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(invocations, ["--apply", "--check", "--check"])
            self.assertNotIn("starting one fresh pass", log)
        finally:
            if daemon.poll() is None:
                send_process_group(daemon.pid, signal.SIGTERM)
                _ = daemon.wait(timeout=TEST_HANG_GUARD_SECS)

    def _limit_event_log(self) -> None:
        config = self.root / "config"
        _ = write_config_fixture(config / "watcher_logs.conf", "events_log_max_mib=1\n")
        self.environment["CONF_DIR"] = str(config)

    def test_a_run_in_a_plain_home_keeps_its_state_in_the_state_folder(self) -> None:
        del self.environment["XDG_STATE_HOME"]
        for name in ("launchctl", "systemctl"):
            _ = self.stub(name, "raise SystemExit(1)\n")
        result = self.run_in_repo("bash", str(self.fixture.watcher))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({path.name for path in self.fixture.state.iterdir()},
                         {"events.log", "last-status", "runner.lock"})
        status = self.script("prioritize/status_watcher.sh")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("last status: ok ", status.stdout)
        self.assertIn("renumber completed, validated", status.stdout)

    def test_a_run_trims_a_large_event_log_before_its_first_line(self) -> None:
        self._limit_event_log()
        self.fixture.state.mkdir(parents=True)
        _ = self.fixture.event_log.write_text("old line\n" * 200_000, encoding="utf-8")
        self.fixture.event_log.chmod(0o600)
        result = self.run_in_repo("bash", str(self.fixture.watcher))
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.fixture.event_log.read_text(encoding="utf-8")
        self.assertLess(len(log), 600_000)
        self.assertTrue(log.startswith("old line\n"))
        self.assertIn("renumber completed, validated", log)
        self.assertNotIn("trim failed", log)
        self.assertEqual(self.fixture.event_log.stat().st_mode & 0o777, 0o600)

    def test_a_failed_trim_writes_one_warning_and_the_ranking_completes(self) -> None:
        broken = self.write(self.root / "broken_trim.py", 'raise SystemExit("first line\\nno limit")\n')
        content = self.fixture.watcher.read_text(encoding="utf-8")
        _ = self.fixture.watcher.write_text(content.replace(str(self.fixture.trim_log), str(broken)), encoding="utf-8")
        result = self.run_in_repo("bash", str(self.fixture.watcher))
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.fixture.event_log.read_text(encoding="utf-8")
        self.assertEqual(log.count("warning: event log trim failed: no limit\n"), 1)
        self.assertNotIn("first line", log)
        self.assertIn("renumber completed, validated", log)

    def _make_filtered_git_vault(self, issue_name: str = "issue.md") -> Path:
        """Turn the fixture root into a vault wired exactly like the real one.

        A real repository, the real strip filter, and one committed issue note
        whose stored blob therefore carries no backlog_rank. That is the only
        setup under which the behaviour being tested even exists: the note has
        to be tracked, filtered, and clean before a rank write can make it look
        modified on stat data alone.
        """
        root = self.fixture.root
        issue = self.fixture.issues / issue_name
        _ = issue.write_text(
            "---\ntitle: sample\nstage: backlog\n---\n\nbody\n",
            encoding="utf-8",
        )
        _ = (root / ".gitattributes").write_text(
            "issues/*.md filter=hanadocs-strip-generated\n", encoding="utf-8"
        )

        def git(*arguments: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["git", "-C", str(root), *arguments], env=self.environment,
                check=True,
                capture_output=True,
                text=True,
            )

        self.initialize_repository(root)
        _ = git("config", "user.email", "watcher-test@example.invalid")
        _ = git("config", "user.name", "watcher test")
        _ = git("config", "commit.gpgsign", "false")
        _ = git(
            "config",
            "filter.hanadocs-strip-generated.clean",
            f"{PY_SHIM} {STRIP_GENERATED}",
        )
        # Only the notes and the attributes file. The fixture also litters this
        # directory with stub tools and cache/state dirs, which are scaffolding
        # rather than vault content and would otherwise show up as changes.
        _ = git("add", "issues", ".gitattributes")
        _ = git("commit", "-q", "-m", "seed")
        return issue

    def _vault_status(self) -> str:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(self.fixture.root),
                "status",
                "--porcelain",
                "--",
                "issues",
            ],
            env=self.environment,
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout

    def _install_ranking_stubs(self, issue: Path, rank: str) -> None:
        """Snapshot reads semantic inputs only; renumber writes a derived rank.

        The split matters: a snapshot that saw the rank it just caused to be
        written would report its own output as a changed input and the watcher
        would loop, which is the same separation the real tools keep.
        """
        _ = self.fixture.snapshot.write_text(
            f'''#!/usr/bin/env python3
import argparse
import hashlib
from pathlib import Path

parser = argparse.ArgumentParser()
_ = parser.add_argument("--output", required=True)
_ = parser.add_argument("--require-complete", action="store_true")
args = parser.parse_args()
text = Path({str(issue)!r}).read_text(encoding="utf-8")
semantic = "".join(
    line for line in text.splitlines(keepends=True)
    if not line.startswith("backlog_rank:")
)
_ = Path(args.output).write_text(
    hashlib.sha256(semantic.encode("utf-8")).hexdigest() + "\\n", encoding="utf-8"
)
''',
            encoding="utf-8",
        )
        _ = self.fixture.renumber.write_text(
            f'''#!/usr/bin/env python3
import sys
from pathlib import Path

issue = Path({str(issue)!r})
if "--apply" in sys.argv:
    text = issue.read_text(encoding="utf-8")
    lines = [
        line for line in text.splitlines(keepends=True)
        if not line.startswith("backlog_rank:")
    ]
    lines.insert(1, "backlog_rank: {rank}\\n")
    _ = issue.write_text("".join(lines), encoding="utf-8")
raise SystemExit(0)
''',
            encoding="utf-8",
        )

    def test_ranking_writes_leave_git_status_quiet(self) -> None:
        issue = self._make_filtered_git_vault()
        self.assertEqual(self._vault_status(), "")
        self._install_ranking_stubs(issue, rank="900001")

        result = self.run_in_repo("bash", str(self.fixture.watcher))
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        # The write really happened, so the note on disk no longer matches its
        # committed blob byte for byte. Without the refresh this is precisely
        # the state in which status reports the note as modified.
        self.assertIn("backlog_rank: 900001", issue.read_text(encoding="utf-8"))
        self.assertEqual(self._vault_status(), "")

        staged = subprocess.run(
            ["git", "-C", str(self.fixture.root), "diff", "--cached", "--name-only"],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(staged.stdout, "", "the refresh must never stage content")

    def test_a_failed_export_does_not_save_success_and_the_same_watcher_run_repairs_it(self) -> None:
        issue = self.fixture.issues / "issue.md"
        _ = issue.write_text(issue_text(), encoding="utf-8")
        _ = self.fixture.goals.write_text(GOALS, encoding="utf-8")
        blocked = self.write(self.root / "export-blocked", "blocked\n")
        _ = self.fixture.renumber.write_text(f'''import os
from pathlib import Path
from scripts.prioritize import renumber, writer_lock
root = Path({str(self.fixture.root)!r})
renumber.PRODUCTION_SCOPE = renumber.Scope(root, root / "issues", root / "prioritization goals.md")
acquire = writer_lock.acquire_writer_lock
writer_lock.acquire_writer_lock = lambda: acquire(root / "writer.lock")
replace = os.replace
def replace_export(source, destination):
    if Path(destination).name == renumber.RANKINGS_FILENAME and Path({str(blocked)!r}).exists():
        raise OSError("export blocked")
    replace(source, destination)
os.replace = replace_export
raise SystemExit(renumber.main())
''', encoding="utf-8")
        stopped = self.run_in_repo("bash", str(self.fixture.watcher))
        self.assertNotEqual(stopped.returncode, 0)
        self.assertIn("backlog_rank: 1", issue.read_text())
        self.assertFalse((self.fixture.cache / "semantic-inputs.json").exists())
        blocked.unlink()
        finished = self.run_in_repo("bash", str(self.fixture.watcher))
        self.assertEqual(finished.returncode, 0, finished.stderr)
        self.assertTrue((self.fixture.cache / "semantic-inputs.json").exists())
        export = self.fixture.root / "backlog-rankings.jsonl"
        self.assertEqual(len(export.read_text().splitlines()), 1)

    def test_a_watcher_stopped_after_its_snapshot_refreshes_the_index_on_an_unchanged_rerun(self) -> None:
        issue = self._make_filtered_git_vault()
        self._install_ranking_stubs(issue, rank="900004")
        self.stop_command("mv", target=str(self.fixture.cache / "semantic-inputs.json"), after=True, kill_parent=True)
        stopped = self.run_in_repo("bash", str(self.fixture.watcher))
        self.assertNotEqual(stopped.returncode, 0)
        self.assertTrue((self.fixture.cache / "semantic-inputs.json").exists())
        self.assertIn(" M issues/issue.md", self._vault_status())
        finished = self.run_in_repo("bash", str(self.fixture.watcher))
        self.assertEqual(finished.returncode, 0, finished.stderr)
        self.assertIn("ranking state unchanged", self.fixture.event_log.read_text())
        self.assertEqual(self._vault_status(), "")
        self.assertEqual(self.git("-C", str(self.fixture.root), "diff", "--cached", "--name-only").stdout, "")

    def test_index_refresh_still_shows_a_real_edit(self) -> None:
        issue = self._make_filtered_git_vault()
        self._install_ranking_stubs(issue, rank="900002")

        # A genuine body change, of the kind the filter does not strip, made
        # before the watcher runs so the refresh has to decide about it.
        _ = issue.write_text(
            issue.read_text(encoding="utf-8") + "a real edit\n", encoding="utf-8"
        )

        result = self.run_in_repo("bash", str(self.fixture.watcher))
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        self.assertIn(" M issues/issue.md", self._vault_status())

    def _trace_vault_filter(self) -> Path:
        trace = self.write(self.root / "filtered-paths", "")
        filter_script = self.write(
            self.root / "clean-filter",
            '#!/bin/sh\n'
            + f'printf "%s\\n" "$1" >> {shlex.quote(str(trace))}\n'
            + f'exec {shlex.join([str(PY_SHIM), str(STRIP_GENERATED)])}\n',
        )
        filter_script.chmod(0o700)
        _ = self.git("-C", str(self.fixture.root), "config", "filter.hanadocs-strip-generated.clean",
                     f"{shlex.quote(str(filter_script))} %f")
        return trace

    def test_a_current_index_is_left_alone(self) -> None:
        issue = self._make_filtered_git_vault()
        trace = self._trace_vault_filter()
        self._install_ranking_stubs(issue, rank="900005")
        first = self.run_in_repo("bash", str(self.fixture.watcher))
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(self._vault_status(), "")
        index = self.fixture.root / ".git" / "index"
        lock_record = index.with_name("main-push-lock.jsonl")
        # Equal timestamps can make Git check the note's content despite matching stat data.
        note_mtime = issue.stat().st_mtime_ns
        os.utime(index, ns=(note_mtime, note_mtime))
        before = index.stat().st_mtime_ns
        holds = lock_record.read_bytes()
        self.assertEqual(len(holds.splitlines()), 1)
        _ = trace.write_text("", encoding="utf-8")

        second = self.run_in_repo("bash", str(self.fixture.watcher))
        self.assertEqual(second.returncode, 0, second.stderr)

        self.assertEqual(index.stat().st_mtime_ns, before)
        self.assertEqual(lock_record.read_bytes(), holds)
        self.assertEqual(trace.read_text(encoding="utf-8"), "")
        self.assertIn("vault git index already current; no refresh needed", self.fixture.event_log.read_text())
        self.assertEqual(self._vault_status(), "")

    def test_index_refresh_filters_only_stale_notes_and_preserves_a_real_edit(self) -> None:
        issue = self._make_filtered_git_vault("issue[x].md")
        note = issue.read_text(encoding="utf-8")
        current = self.write(self.fixture.issues / "issuex.md", note)
        # Git can check a recently added note again when it writes the index.
        os.utime(current, (1, 1))
        edited = self.write(self.fixture.issues / "edited[note].md", note)
        vault = str(self.fixture.root)
        _ = self.git("-C", vault, "add", "issues")
        _ = self.git("-C", vault, "commit", "-m", "Add two notes")
        self.assertEqual(self._vault_status(), "")
        trace = self._trace_vault_filter()
        _ = edited.write_text(note + "a real edit\n", encoding="utf-8")
        self._install_ranking_stubs(issue, rank="900006")

        result = self.run_in_repo("bash", str(self.fixture.watcher))
        self.assertEqual(result.returncode, 0, result.stderr)

        filtered = trace.read_text(encoding="utf-8").splitlines()
        self.assertNotIn("issues/issuex.md", filtered)
        self.assertIn("issues/issue[x].md", filtered)
        self.assertEqual(self._vault_status(), " M issues/edited[note].md\n")
        self.assertEqual(self.git("-C", vault, "diff", "--cached", "--name-only").stdout, "")
        self.assertIn("refreshed vault git index after ranking writes; stale entries=2",
                      self.fixture.event_log.read_text())

    def test_index_refresh_unstages_an_edit_made_during_the_refresh(self) -> None:
        issue = self._make_filtered_git_vault()
        vault = str(self.fixture.root)
        self._install_ranking_stubs(issue, rank="900008")
        # The stub edits the note after the diff reads it and before the add runs.
        _ = self.stub("git", f'''import os
import sys
from pathlib import Path

args = sys.argv[1:]
if "--renormalize" in args:
    note = Path({str(issue)!r})
    _ = note.write_text(note.read_text(encoding="utf-8") + "an edit during the refresh\\n", encoding="utf-8")
os.execv(os.environ["TEST_REAL_GIT"], ["git", *args])
''')

        result = self.run_in_repo("bash", str(self.fixture.watcher))

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("-C", vault, "diff", "--cached", "--name-only").stdout, "")
        self.assertEqual(self._vault_status(), " M issues/issue.md\n")
        self.assertIn("unstaged real edits that arrived during the index refresh=1",
                      self.fixture.event_log.read_text())

    def test_index_refresh_aborts_when_git_diff_fails_mid_path(self) -> None:
        issue = self._make_filtered_git_vault()
        vault = str(self.fixture.root)
        _ = issue.write_text(issue.read_text(encoding="utf-8") + "a real edit\n", encoding="utf-8")
        self._install_ranking_stubs(issue, rank="900007")
        index = self.fixture.root / ".git" / "index"
        before = index.read_bytes()
        _ = self.stub("git", '''import os
import sys

args = sys.argv[1:]
if "diff" in args and "--name-only" in args and "-z" in args:
    sys.stdout.write("issues/issu")
    raise SystemExit(2)
os.execv(os.environ["TEST_REAL_GIT"], ["git", *args])
''')

        result = self.run_in_repo("bash", str(self.fixture.watcher))

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("-C", vault, "diff", "--cached", "--name-only").stdout, "")
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(self._vault_status(), " M issues/issue.md\n")
        self.assertIn("warning: vault git index refresh failed", self.fixture.event_log.read_text())

    def test_index_refresh_handles_a_path_list_over_the_argument_limit(self) -> None:
        issue = self._make_filtered_git_vault()
        note = issue.read_text(encoding="utf-8")
        vault = str(self.fixture.root)
        # Without batching, ls-files gets 7 fixed arguments and 66 paths. The stub permits 72 arguments.
        notes = [self.write(self.fixture.issues / f"issue[{index:03}].md", note) for index in range(66)]
        _ = self.git("-C", vault, "add", "issues")
        _ = self.git("-C", vault, "commit", "-m", "Add issue notes")
        for path in notes:
            _ = path.write_text(note.replace("stage:", "backlog_rank: 900008\nstage:"), encoding="utf-8")
        _ = self.stub("git", '''import os
import sys

args = sys.argv[1:]
if len(args) > 72:
    print("git: argument list too long", file=sys.stderr)
    raise SystemExit(126)
os.execv(os.environ["TEST_REAL_GIT"], ["git", *args])
''')

        result = self.run_in_repo("bash", str(self.fixture.watcher))

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._vault_status(), "")
        self.assertEqual(self.git("-C", vault, "diff", "--cached", "--name-only").stdout, "")
        self.assertIn(f"refreshed vault git index after ranking writes; stale entries={len(notes)}",
                      self.fixture.event_log.read_text())

    def test_index_refresh_skipped_when_no_filter_configured(self) -> None:
        issue = self._make_filtered_git_vault()
        _ = subprocess.run(
            [
                "git",
                "-C",
                str(self.fixture.root),
                "config",
                "--unset",
                "filter.hanadocs-strip-generated.clean",
            ],
            check=True,
            capture_output=True,
        )
        self._install_ranking_stubs(issue, rank="900003")

        result = self.run_in_repo("bash", str(self.fixture.watcher))
        self.assertEqual(result.returncode, 0, msg=result.stderr)

        log = self.fixture.event_log.read_text(encoding="utf-8")
        self.assertIn("vault clean filter not configured", log)

    def test_daemon_retries_concurrent_edits_without_error_backoff(self) -> None:
        attempt_marker = self.fixture.root / "concurrent-attempt"
        _ = self.fixture.renumber.write_text(
            f'''#!/usr/bin/env python3
import sys
from pathlib import Path

marker = Path({str(attempt_marker)!r})
if "--apply" in sys.argv and not marker.exists():
    marker.write_text("retry\\n", encoding="utf-8")
    raise SystemExit(3)
raise SystemExit(0)
''',
            encoding="utf-8",
        )

        daemon = self.enterContext(launch_process(
            ["bash", str(self.fixture.watcher), "--daemon"],
            env=self.environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ))
        try:
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            log = ""
            status = ""
            while time.monotonic() < deadline:
                if self.fixture.event_log.exists():
                    log = self.fixture.event_log.read_text(encoding="utf-8")
                if self.fixture.last_status.exists():
                    status = self.fixture.last_status.read_text(encoding="utf-8")
                if status.startswith("ok ") and "coalescing and retrying" in log:
                    break
                time.sleep(0.02)
            else:
                self.fail(
                    "daemon did not promptly retry a concurrent edit; "
                    + f"status={status!r} log={log!r}"
                )

            self.assertNotIn("detected change was not ranked exit=3", log)
            self.assertNotIn("error: renumber apply failed exit=3", log)
        finally:
            if daemon.poll() is None:
                send_process_group(daemon.pid, signal.SIGTERM)
                _ = daemon.wait(timeout=TEST_HANG_GUARD_SECS)


if __name__ == "__main__":
    _ = unittest.main()

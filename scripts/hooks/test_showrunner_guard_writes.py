"""Test the guard report in private staff folders and checkouts."""
from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from textwrap import dedent
from typing import cast, override

from scripts.hooks.test_showrunner_guard import (
    CLAUDE_COMMANDS,
    CLAUDE_MATCHER,
    CODEX_COMMANDS,
    DRIVER,
    ROOT,
    GuardFixture,
    GuardReadinessFixture,
    guard_group,
    json_object,
)
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS


class GuardWriteTests(GuardFixture):
    state: Path = Path()
    snapshot: Path = Path()
    log: Path = Path()
    tracked: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.environment["SHOWRUNNER_STATE_DIR"] = str(self.root / "state")
        self.state = self.root / "state" / self.owner_notes.name
        self.state.mkdir(parents=True)
        self.snapshot = self.state / "session" / f"guard-snapshot-{self.session_id}.json"
        self.log = self.state / "guard-writes.log"
        self.create_main()
        self.run_git(self.other_main, "init", "--initial-branch=main")
        self.tracked = self.main / "script.py"
        _ = self.tracked.write_text("# saved\n")
        _ = self.git("add", "--", self.tracked.name)
        _ = self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Save script")
        self.set_budget("2")

    def run_git(self, checkout: Path, *args: str) -> None:
        _ = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, check=True,
                           env=self.environment, timeout=TEST_HANG_GUARD_SECS)

    def set_budget(self, seconds: str) -> None:
        _ = (self.main / "config/showrunner_write_guard.conf").write_text(
            "# range: 0.001..\npolicy_timeout_seconds=2\n"
            + f"# range: 0.001..\nreport_budget_seconds={seconds}\n")

    def hook(self, call: str, *, post: bool = False, codex: bool = False,
             command: str = "", driver: str = DRIVER, session: str | None = None, fault: str = "",
             timeout: float = TEST_HANG_GUARD_SECS) -> subprocess.CompletedProcess[str]:
        event = "PostToolUse" if post else "PreToolUse"
        if codex:
            prefix = "post" if post else "pre"
            front = str(ROOT / "scripts/hooks" / f"{prefix}-tool-use-showrunner-guard-codex.py")
            patch_path = self.outside / "note.txt"
            tool_input = {"command": f"*** Begin Patch\n*** Add File: {patch_path}\n+test\n*** End Patch"}
        else:
            front = "dispatch post" if post else "dispatch"
            tool_input = {"file_path": str(self.outside / "note.txt")}
        if command:
            tool_input = {"command": command}
        payload = {
            "session_id": self.session_id if session is None else session,
            "tool_use_id": call, "cwd": str(self.main),
            "tool_name": "Bash" if command else "apply_patch" if codex else "Edit",
            "tool_input": tool_input, "hook_event_name": event,
        }
        return self.run_fixture(["-c", driver, front, json.dumps(self.fixtures), fault], payload, timeout=timeout)

    def lines(self) -> list[dict[str, object]]:
        return [json_object(cast(object, json.loads(line))) for line in self.log.read_text().splitlines()]

    def test_consecutive_calls_replace_one_snapshot(self) -> None:
        for codex, call in ((False, "first"), (True, "second")):
            self.assert_allow(self.hook(call, codex=codex))
            self.assertEqual(list(self.snapshot.parent.iterdir()), [self.snapshot])
            saved = json_object(cast(object, json.loads(self.snapshot.read_text())))
            self.assertEqual((saved["session_id"], saved["tool_use_id"]), (self.session_id, call))
            self.assertEqual(set(json_object(saved["checkouts"])), {str(self.main), str(self.other_main)})
            self.assert_allow(self.hook(call, codex=codex, post=True))
        self.assertFalse(self.log.exists())

    def test_overlapping_calls_compare_only_the_matching_snapshot(self) -> None:
        self.assert_allow(self.hook("first"))
        self.assert_allow(self.hook("second"))
        _ = self.tracked.write_text("# after both calls start\n")
        self.assert_allow(self.hook("first", post=True))
        self.assert_allow(self.hook("second", post=True))
        first, second = self.lines()
        self.assertEqual(first, {"session_id": self.session_id, "tool_use_id": "first",
                                 "event": "partial coverage", "reason": "no matching snapshot"})
        self.assertEqual(second["event"], "observed changes")
        self.assertEqual(second["tool_use_id"], "second")

    def test_wrap_keeps_the_staff_folder_absent(self) -> None:
        self.assert_allow(self.hook("before-wrap"))
        self.assertTrue(self.snapshot.is_file())
        shutil.rmtree(self.state)
        self.assert_allow(self.hook("before-wrap", post=True))
        self.assert_allow(self.hook("after-wrap"))
        self.assertFalse(self.state.exists())
        self.state.mkdir()
        source = """
        import os
        import shutil
        from scripts.hooks import showrunner_guard_writes
        original = showrunner_guard_writes._checkouts
        def capture_after_wrap(*args, **kwargs):
            shutil.rmtree(Path(os.environ["SHOWRUNNER_STATE_DIR"]) / OWNER)
            return original(*args, **kwargs)
        showrunner_guard_writes._checkouts = capture_after_wrap
        """
        driver = DRIVER.replace('if front in ("dispatch",',
                                dedent(source).replace("OWNER", repr(self.state.name)) + '\nif front in ("dispatch",')
        self.assert_allow(self.hook("during-capture", driver=driver))
        self.assertFalse(self.state.exists())

    def test_script_write_reports_the_tracked_path(self) -> None:
        _ = self.tracked.write_text("# already dirty\n")
        script = [sys.executable, "-c", "from pathlib import Path; Path('script.py').write_text('# edited\\n')"]
        command = shlex.join(script)
        self.assert_allow(self.hook("script-write", command=command))
        _ = subprocess.run(script, cwd=self.main, env=self.environment, check=True, timeout=TEST_HANG_GUARD_SECS)
        self.assert_allow(self.hook("script-write", command=command, post=True))
        line, = self.lines()
        self.assertEqual(line["event"], "observed changes")
        self.assertEqual(line["checkouts"], {str(self.main): {"worktree": ["script.py"]}})

    def test_runtime_paths_and_index_refresh_do_not_report(self) -> None:
        _ = (self.main / ".gitattributes").write_text("script.py filter=fixture\n")
        _ = self.git("config", "filter.fixture.clean", "touch .git/filter-called && cat")
        _ = self.git("config", "filter.fixture.required", "true")
        self.tracked.touch()
        self.assert_allow(self.hook("runtime"))
        filter_called = self.main / ".git/filter-called"
        self.assertFalse(filter_called.exists())
        for path in ("debug/trace", "telemetry/event", "cache/item", "backups/copy", "jobs/active",
                     "stats-cache.json", "daemon.log", "script/__pycache__/cache.pyc",
                     "config/accounts.json", "config/accounts.lock", "config/showrunners.json",
                     "config/showrunners.lock", "config/models.conf.fixture"):
            target = self.main / path
            target.parent.mkdir(parents=True, exist_ok=True)
            _ = target.write_text("runtime\n")
        self.tracked.touch()
        _ = self.git("update-index", "--refresh")
        filter_called.unlink(missing_ok=True)
        self.assert_allow(self.hook("runtime", post=True))
        self.assertFalse(filter_called.exists())
        self.assertFalse(self.log.exists())

        # Keep every other config path and paths in other protected checkouts.
        _ = (self.main / ".git/info/exclude").write_text("/config/new.conf\n")
        self.assert_allow(self.hook("config"))
        _ = (self.main / "config/new.conf").write_text("setting=value\n")
        cache = self.other_main / "cache"
        cache.mkdir()
        _ = (cache / "source").write_text("new\n")
        self.assert_allow(self.hook("config", post=True))
        line, = self.lines()
        self.assertEqual(line["checkouts"], {
            str(self.main): {"untracked": ["config/new.conf"]},
            str(self.other_main): {"untracked": ["cache/source"]},
        })

    def test_overlapping_sync_reports_observed_index_and_ref_changes(self) -> None:
        self.assert_allow(self.hook("sync", codex=True))
        _ = self.tracked.write_text("# approved update\n")
        _ = self.git("add", "--", self.tracked.name)
        _ = self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Sync")
        self.assert_allow(self.hook("sync", post=True, codex=True))
        line, = self.lines()
        self.assertEqual(line["event"], "observed changes")
        self.assertEqual(line["checkouts"], {str(self.main): {
            "index": [self.tracked.name], "refs": [".git/refs/heads/main"],
        }})

    def test_expired_budget_reports_partial_coverage_once(self) -> None:
        self.assert_allow(self.hook("slow", codex=True))
        self.assertTrue(self.snapshot.is_file())
        self.set_budget("0.001")
        driver = DRIVER.replace('if front in ("dispatch",', """
from scripts.hooks import showrunner_guard_writes
def expired(*args, **kwargs):
    raise TimeoutError("fixture capture deadline")
showrunner_guard_writes._checkouts = expired
if front in ("dispatch",""")
        self.assert_allow(self.hook("slow", post=True, codex=True, driver=driver))
        line, = self.lines()
        self.assertEqual((line["event"], line["reason"]), ("partial coverage", "report budget expired"))

    def test_codex_reuses_slow_enrollment_reads(self) -> None:
        driver = DRIVER.replace('code = main(**dependencies)', dedent("""
            import os
            from scripts.production import staff

            read_text = Path.read_text
            staff_reads = {"enrollment": 0, "discovery": 0}
            phase = "enrollment"
            document_reads = 0

            def slow_read(path, *args, **kwargs):
                global document_reads
                if path == Path(os.environ["STAFF_FILE"]):
                    staff_reads[phase] += 1
                    time.sleep(0.3)
                if path.name == "owner-production-live.md":
                    document_reads += 1
                    time.sleep(3.1)
                return read_text(path, *args, **kwargs)

            def read_document(document):
                global phase
                if document.name == "owner-production-live.md":
                    document.read_text()
                    staff.local_snapshot()
                    phase = "discovery"
                elif str(document) in paths:
                    staff.local_snapshot()
                return resolve(document)

            Path.read_text = slow_read
            dependencies["resolver"] = read_document
            code = main(**dependencies)
            expected_discovery_reads = int(Path(front).name.startswith("pre-"))
            assert staff_reads == {"enrollment": 1, "discovery": expected_discovery_reads}, staff_reads
            assert document_reads == 1, document_reads
        """))
        self.assert_allow(self.hook("slow-reads", codex=True, driver=driver, timeout=8))
        _ = self.tracked.write_text("# changed\n")
        self.assert_allow(self.hook("slow-reads", codex=True, post=True, driver=driver, timeout=6))
        line, = self.lines()
        self.assertEqual(line["event"], "observed changes")

    def test_snapshot_requires_both_ids_and_post_fault_exits_zero(self) -> None:
        for call, session in (("", self.session_id), ("../bad", self.session_id), ("valid", "../bad")):
            result = self.hook(call, session=session)
            self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
            self.assertFalse((self.state / "session").exists())
        self.assert_allow(self.hook("valid"))
        _ = self.snapshot.write_text("invalid\n")
        result = self.hook("valid", post=True)
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
        self.assertRegex(result.stderr, r"^showrunner guard report: [^\n]+\n\Z")
        self.assertFalse(self.log.exists())
        for codex in (False, True):
            with self.subTest(codex=codex, fault="malformed staff row"), self.malformed_staff_row():
                result = self.hook("valid", post=True, codex=codex, session="unregistered-session")
                self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
                self.assertIn("showrunner guard report: staff row must be an object", result.stderr)
            with self.subTest(codex=codex, fault="stalled document"), self.stalled_document():
                result = self.hook("valid", post=True, codex=codex, fault="stalled document")
                self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)
                self.assertIn("showrunner guard report: The local enrollment check exceeded its deadline.", result.stderr)


class GuardReportReadinessTests(GuardReadinessFixture):
    def test_record_ready_requires_both_post_tool_registrations(self) -> None:
        _ = self.commit_fixture_main()
        settings = self.main / "settings.json"
        registry = self.codex_home / "hooks.json"
        self.prepare_app_server()
        destination = self.root / "proof.json"
        _ = destination.write_text("{}\n")
        for missing in ("Claude", "Codex"):
            with self.subTest(client=missing):
                _ = settings.write_text(json.dumps({"hooks": {
                    event: [guard_group(CLAUDE_MATCHER, command)]
                    for event, command in CLAUDE_COMMANDS.items() if missing != "Claude" or event != "PostToolUse"
                }}))
                _ = registry.write_text(json.dumps({"hooks": {
                    event: [guard_group("Bash|apply_patch", command)]
                    for event, command in CODEX_COMMANDS.items() if missing != "Codex" or event != "PostToolUse"
                }}))
                self.trust_registrations((self.codex_home,))
                result = self.record_ready((settings, settings), (self.codex_home, self.codex_home), destination)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f"missing {missing} PostToolUse guard", result.stderr)
                self.assertEqual(destination.read_text(), "{}\n")

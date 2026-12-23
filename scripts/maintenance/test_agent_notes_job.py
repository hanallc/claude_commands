"""Deadlines isolate maintenance failures; completed parts survive an interrupted pass."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from typing import cast, override
from unittest.mock import ANY, patch

from scripts.hooks import stop_failure
from scripts.lib import main_publish
from scripts.lib.git_test_support import fixture_git_environment
from scripts.lint.memory_test_support import write_config_fixture
from scripts.maintenance import agent_notes_job as job
from scripts.maintenance import vault_commit
from scripts.maintenance.settings import InvalidPartSchedule, Part, Schedule, settings
from scripts.maintenance.test_vault_save import job_config_fixture
from scripts.production.staff_test_support import isolated_staff_file, unit_membership


class JobTests(unittest.TestCase):
    root: Path = Path()
    config: Path = Path()

    @override
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / "agent_notes.conf"
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        _ = write_config_fixture(self.config, job_config_fixture())
        self.enterContext(patch.dict(os.environ, {
            **fixture_git_environment(self.root),
            "HOME": str(self.root), "XDG_STATE_HOME": str(self.root), "CONF_DIR": str(self.root)}, clear=True))

    def test_rate_limit_starts_one_refusal_pass_while_the_job_lock_is_free(self) -> None:
        def notify(error: str) -> None:
            payload = json.dumps({"hook_event_name": "StopFailure", "error": error})
            with patch.object(sys, "stdin", io.StringIO(payload)):
                stop_failure.main()

        def launch(command: list[str], **options: object) -> None:
            self.assertEqual(command, [str(job.ROOT / "scripts/lib/py"), str(Path(job.__file__).resolve()),
                                       "--refusals-if-idle"])
            self.assertTrue(options["start_new_session"])
            self.assertEqual(options["stdin"], subprocess.DEVNULL)
            with patch.object(sys, "argv", command[1:]):
                self.assertEqual(job.main(), 0)

        def active(part: Part, _cadence: Schedule, _deadline: float) -> job.PartResult:
            self.assertEqual(part, Part.REFUSALS)
            self.assertEqual(run.call_count, 1)
            notify("rate_limit")
            return job.PartResult(part, job.Outcome.SUCCESS, 0, 0)

        with (patch.object(subprocess, "Popen", side_effect=launch) as child,
              patch.object(job, "run_part", side_effect=active) as run,
              redirect_stdout(io.StringIO()) as output):
            notify("authentication_failed")
            child.assert_not_called()
            with (patch.object(sys, "platform", "darwin"),
                  patch.object(main_publish, "forward", return_value=0) as forward):
                notify("rate_limit")
                child.assert_called_once()
                forward.assert_called_once_with("maintenance/agent_notes_job.py", ["--refusals-if-idle"],
                                                label="agent-notes", ssh_program="ssh")
                run.assert_not_called()
            with patch.object(sys, "platform", "linux"):
                notify("rate_limit")
        run.assert_called_once_with(Part.REFUSALS, ANY, ANY)
        self.assertIn("another pass is running", output.getvalue())

    def test_refusal_part_hands_moves_to_the_detached_batch_before_stopping(self) -> None:
        from scripts.accounts import refusal_watch, moves
        from scripts.agents import stop_resume
        from scripts.herdr import turn_end
        from scripts.message import sessions

        def refusal_pass(**_options: object) -> list[str]:
            results = stop_resume.move_sessions(["member"], "claude5", why="auto: head", cause="auto",
                                               source_accounts={"member": "claude4"})
            self.assertEqual(results, [stop_resume.MoveHandedOff("member")])
            return []

        with (patch.dict(os.environ, {"HOME": str(self.root)}),
              patch.object(refusal_watch, "run", side_effect=refusal_pass),
              patch.object(stop_resume, "_detach") as detach,
              patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_stop") as stop,
              patch.object(moves, "append_move") as append,
              patch.object(turn_end, "report_quota_refusals", return_value=[]) as quota_refusals,
              patch.object(turn_end, "report_ended_turns", return_value=[]) as ended_turns):
            self.assertEqual(job._perform(Part.REFUSALS), 0)  # pyright: ignore[reportPrivateUsage]
        quota_refusals.assert_called_once_with()
        ended_turns.assert_called_once_with()
        stop.assert_not_called()
        append.assert_not_called()
        detach.assert_called_once_with(["batch", "--target", "claude5", "--why", "auto: head", "--cause", "auto",
            "--warn-seconds", "0", "--request-id", ANY,
            "--source-account", "member=claude4", "--", "member"], "move", log=ANY, log_fd=ANY)

    def test_quota_part_hands_its_automatic_move_to_a_detached_batch(self) -> None:
        from scripts.accounts import accounts, moves
        from scripts.agents import stop_resume
        from scripts.lib import live_settings, mac_wake
        from scripts.message import sessions
        from scripts.whoami import agent_accounts, agent_notes, note_file, quota_alert, usage_store

        def quota_pass(*_notes: object, **_options: object) -> list[str]:
            results = stop_resume.move_sessions(["member"], "claude5", why="claude4 at 90%", cause="auto",
                                               source_accounts={"member": "claude4"})
            self.assertEqual(results, [stop_resume.MoveHandedOff("member")])
            return ["moved"]

        output = io.StringIO()
        with (patch.dict(os.environ, {"HOME": str(self.root)}),
              patch.object(agent_accounts, "observe_workers_home"),
              patch.object(accounts, "claude_account_selection"),
              patch.object(agent_notes, "timer_usage_signature", return_value="fixture"),
              patch.object(quota_alert, "codex_alert_pass", return_value=[]) as codex_pass,
              patch.object(agent_notes, "watch_usage", return_value=[]),
              patch.object(note_file, "read_notes", return_value=[]),
              patch.object(quota_alert, "alert", side_effect=quota_pass),
              patch.object(live_settings, "publish_waiting", return_value=[]),
              patch.object(mac_wake, "start", return_value=[]),
              patch.object(stop_resume, "_detach") as detach,
              patch.object(stop_resume, "_tab_of", side_effect=stop_resume.SessionNotFound),
              patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              patch.object(stop_resume, "_stop") as stop,
              patch.object(moves, "append_move") as append,
              redirect_stdout(output)):
            _ = write_config_fixture(self.root / "accounts.conf", "usage_stale_minutes=10\n")
            observed = datetime.now(timezone.utc) - timedelta(seconds=400)
            usage_store.save_timer_usage("fixture", [agent_accounts.Report("Codex")], observed)
            self.assertEqual(job._perform(Part.QUOTA), 0)  # pyright: ignore[reportPrivateUsage]
        codex_pass.assert_called_once_with(ANY, [ANY], observed)
        self.assertEqual(output.getvalue(), "moved\n")
        stop.assert_not_called()
        append.assert_not_called()
        detach.assert_called_once()
        self.assertEqual(cast(list[str], detach.call_args.args[0])[:3], ["batch", "--target", "claude5"])

    def test_successful_parts_are_saved_and_a_rerun_retries_only_the_failure(self) -> None:
        def part(name: Part, _cadence: Schedule, _deadline: float) -> job.PartResult:
            return job.PartResult(name, job.Outcome.FAILED if name is Part.LOGINS else job.Outcome.SUCCESS,
                                  0, 1 if name is Part.LOGINS else 0)
        with patch.object(job, "run_part", side_effect=part):
            first = job.run_job()
        self.assertEqual([item.part for item in first if item.exit_code], [Part.LOGINS])
        saved = cast(dict[str, object], json.loads((self.root / "agent-notes/job/completed.json").read_text()))
        self.assertEqual(set(saved), {part.value for part in Part if part is not Part.LOGINS})
        with patch.object(job, "run_part", return_value=job.PartResult(Part.LOGINS, job.Outcome.SUCCESS, 0, 0)) as run:
            _ = job.run_job()
            self.assertEqual(run.call_args.args[0], Part.LOGINS)
            run.assert_called_once()
        path = self.root / "agent-notes/job/completed.json"
        before = path.read_bytes(), path.stat().st_mtime_ns
        with patch.object(job, "run_part") as run:
            self.assertTrue(all(item.outcome is job.Outcome.NOT_DUE for item in job.run_job()))
        run.assert_not_called()
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_quota_follows_notes_and_vault_follows_all_writers(self) -> None:
        notes_done = Event()
        finished: set[Part] = set()
        def part(name: Part, _cadence: Schedule, _deadline: float) -> job.PartResult:
            if name is Part.QUOTA:
                self.assertTrue(notes_done.is_set())
            if name is Part.VAULT:
                self.assertEqual(finished, set(Part) - {Part.VAULT, Part.VAULT_SAVE})
            if name is Part.VAULT_SAVE:
                self.assertEqual(finished, set(Part) - {Part.VAULT_SAVE})
            finished.add(name)
            if name is Part.NOTES:
                notes_done.set()
            return job.PartResult(name, job.Outcome.SUCCESS, 0, 0)
        with patch.object(job, "run_part", side_effect=part):
            self.assertTrue(all(item.exit_code == 0 for item in job.run_job()))

    def test_logins_part_calls_the_reminder_with_utc_time_and_prints_its_lines(self) -> None:
        from scripts.accounts import login_sittings

        calls: list[datetime] = []

        def remind(now: datetime) -> list[str]:
            calls.append(now)
            return ["fixture sitting reminder", "fixture safety reminder"]

        before = datetime.now(timezone.utc)
        with (patch.object(login_sittings, "run", side_effect=remind),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(job._perform(Part.LOGINS), 0)  # pyright: ignore[reportPrivateUsage]
        after = datetime.now(timezone.utc)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].tzinfo, timezone.utc)
        self.assertLessEqual(before, calls[0])
        self.assertLessEqual(calls[0], after)
        self.assertEqual(output.getvalue(), "fixture sitting reminder\nfixture safety reminder\n")

    def test_notes_part_prints_a_role_activity_error_and_still_succeeds(self) -> None:
        from scripts.accounts import account_faults, accounts, role_activity
        from scripts.whoami import agent_notes

        reading = accounts.StatusReading((), (), (), timezone.utc, datetime.now(timezone.utc))
        with (patch.object(agent_notes, "update", return_value=["fixture note"]),
              patch.object(accounts, "read_status", return_value=reading) as status,
              patch.object(role_activity, "sample", side_effect=OSError("disk\nfull")) as sample,
              patch.object(account_faults, "run") as faults,
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(job._perform(Part.NOTES), 0)  # pyright: ignore[reportPrivateUsage]
        sample.assert_called_once_with(reading, ANY)
        status.assert_called_once_with(source=accounts.StoredUsageOnly())
        faults.assert_not_called()
        self.assertEqual(output.getvalue(), "fixture note\nrole activity: disk full\n")

    def test_notes_part_on_natedev_passes_the_same_reading_to_the_fault_watch(self) -> None:
        from scripts.accounts import account_faults, accounts, role_activity
        from scripts.agents import remote
        from scripts.whoami import agent_notes

        reading = accounts.StatusReading((), ("* fixture fault",), (), timezone.utc, datetime.now(timezone.utc),
                                         hand_steps=("* fixture login",))
        with (patch.object(agent_notes, "update", return_value=[]),
              patch.object(accounts, "read_status", return_value=reading),
              patch.object(role_activity, "sample") as activity,
              patch.object(remote, "this_machine", return_value="natedev"),
              patch.object(account_faults, "run", side_effect=ValueError("fixture\nList")) as faults,
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(job._perform(Part.NOTES), 0)  # pyright: ignore[reportPrivateUsage]
        activity.assert_called_once_with(reading, ANY)
        faults.assert_called_once_with(("* fixture fault",), ("* fixture login",), ANY, timezone.utc)
        self.assertEqual(output.getvalue(), "account faults: fixture List\n")

    def test_notes_part_on_the_mac_files_no_fault_bug(self) -> None:
        from scripts.accounts import account_faults, accounts, role_activity
        from scripts.agents import remote
        from scripts.whoami import agent_notes

        reading = accounts.StatusReading((), ("* fixture fault",), (), timezone.utc, datetime.now(timezone.utc))
        with (patch.object(agent_notes, "update", return_value=[]),
              patch.object(accounts, "read_status", return_value=reading),
              patch.object(role_activity, "sample"),
              patch.object(remote, "this_machine", return_value="mac"),
              patch.object(account_faults, "run") as faults):
            self.assertEqual(job._perform(Part.NOTES), 0)  # pyright: ignore[reportPrivateUsage]
        faults.assert_not_called()

    def test_logins_part_uses_its_configured_interval_and_deadline_in_the_job(self) -> None:
        self.assertEqual(settings().parts[Part.LOGINS], Schedule(120, 45))
        _ = write_config_fixture(self.config, "parts.logins.interval_seconds=17\nparts.logins.timeout_seconds=9\n")
        calls: list[tuple[Part, Schedule]] = []

        def part(name: Part, cadence: Schedule, _deadline: float) -> job.PartResult:
            calls.append((name, cadence))
            return job.PartResult(name, job.Outcome.SUCCESS, 0, 0)

        with patch.object(job, "run_part", side_effect=part):
            with patch.object(time, "time", return_value=1000):
                first = job.run_job()
            self.assertIn(Part.LOGINS, [result.part for result in first if result.outcome is job.Outcome.SUCCESS])
            calls.clear()
            with patch.object(time, "time", return_value=1016):
                before_due = job.run_job()
            self.assertTrue(all(result.outcome is job.Outcome.NOT_DUE for result in before_due))
            self.assertEqual(calls, [])
            with patch.object(time, "time", return_value=1017):
                _ = job.run_job()
        self.assertEqual(calls, [(Part.LOGINS, Schedule(17, 9))])

    def test_logins_part_runs_while_notes_are_still_running(self) -> None:
        logins_started = Event()

        def part(name: Part, _cadence: Schedule, _deadline: float) -> job.PartResult:
            if name is Part.LOGINS:
                logins_started.set()
            if name is Part.NOTES:
                self.assertTrue(logins_started.wait(timeout=5))
            return job.PartResult(name, job.Outcome.SUCCESS, 0, 0)

        with patch.object(job, "run_part", side_effect=part):
            self.assertTrue(all(result.outcome is job.Outcome.SUCCESS for result in job.run_job()))
        self.assertTrue(logins_started.is_set())

    def test_folder_size_part_calls_the_check(self) -> None:
        from scripts.maintenance import folder_size

        with (patch.dict(os.environ, {"HOME": str(self.root)}),
              patch.object(folder_size, "run") as check):
            self.assertEqual(job._perform(Part.FOLDER_SIZE), 0)  # pyright: ignore[reportPrivateUsage]
        check.assert_called_once_with()

    def vault_git(self, *arguments: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.root / "rust/hanadocs"), *arguments], check=True,
            capture_output=True, text=True,
        ).stdout.rstrip("\n")

    def init_vault(self) -> Path:
        vault = self.root / "rust/hanadocs"
        vault.mkdir(parents=True)
        _ = self.vault_git("init", "-q", "-b", "main")
        _ = self.vault_git("config", "user.name", "Fixture")
        _ = self.vault_git("config", "user.email", "fixture@example.test")
        _ = self.vault_git("config", "commit.gpgsign", "false")
        return vault

    def test_phase_notes_join_an_existing_commit_without_causing_note_only_commits(self) -> None:
        vault = self.init_vault()
        git = self.vault_git
        agent_note = vault / "agents/notes.md"
        agent_note.parent.mkdir()
        _ = agent_note.write_text("date_modified: 1\noriginal agent note\n")
        hand = vault / "hand.md"
        _ = hand.write_text("original hand note\n")
        old_note = vault / "showrunners/show/old-unit.md"
        old_note.parent.mkdir(parents=True)
        _ = old_note.write_text(f"---\nphase_table: true\nunit: {unit_membership('show', 'old-unit').id}\n---\nold unit\n")
        _ = git("add", ".")
        _ = git("commit", "-qm", "Initial notes")
        original_head = git("rev-parse", "HEAD")
        old_note.unlink()
        note = old_note.with_name("new-unit.md")
        note_text = f"---\nphase_table: true\nunit: {unit_membership('show', 'new-unit').id}\n---\nnew unit\n"
        _ = note.write_text(note_text)
        _ = hand.write_text("unrelated hand change\n")
        _ = git("add", "hand.md")

        with patch.object(Path, "home", return_value=self.root), patch("builtins.print"):
            self.assertEqual(job._perform(Part.VAULT), 0)  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(git("rev-parse", "HEAD"), original_head)
            _ = agent_note.write_text("date_modified: 2\noriginal agent note\n")
            self.assertEqual(job._perform(Part.VAULT), 0)  # pyright: ignore[reportPrivateUsage]
            self.assertEqual(git("rev-parse", "HEAD"), original_head)
            _ = agent_note.write_text("date_modified: 3\nchanged agent note\n")
            self.assertEqual(job._perform(Part.VAULT), 0)  # pyright: ignore[reportPrivateUsage]

        self.assertEqual(git("rev-list", "--count", "HEAD"), "2")
        self.assertEqual(git("show", "HEAD:showrunners/show/new-unit.md"), note_text.strip())
        self.assertNotIn("showrunners/show/old-unit.md", git("ls-tree", "-r", "--name-only", "HEAD").splitlines())
        self.assertEqual(git("show", "HEAD:hand.md"), "original hand note")
        self.assertEqual(git("status", "--porcelain"), "M  hand.md")

    def test_content_commit_leaves_unrelated_showrunner_markdown_unchanged(self) -> None:
        vault = self.init_vault()
        folder = vault / "showrunners/tools"
        folder.mkdir(parents=True)
        agent_note = vault / "agents/notes.md"
        agent_note.parent.mkdir()
        _ = agent_note.write_text("original agent note\n")
        design = folder / "design.md"
        deleted = folder / "deleted-design.md"
        _ = design.write_text("original design\n")
        _ = deleted.write_text("kept design\n")
        _ = self.vault_git("add", ".")
        _ = self.vault_git("commit", "-qm", "Initial notes")

        _ = design.write_text("unrelated design edit\n")
        _ = self.vault_git("add", "showrunners/tools/design.md")
        deleted.unlink()
        personal = folder / "personal.md"
        _ = personal.write_text("# Personal note\nphase_table: true\n")
        disabled = folder / "disabled.md"
        _ = disabled.write_text("---\nphase_table: false\nproduction: tools\nunit: disabled\n---\n")
        phase = folder / "unit.md"
        phase_text = f"---\nphase_table: true\nunit: {unit_membership('tools', 'tools-unit').id}\n---\n"
        _ = phase.write_text(phase_text)
        _ = agent_note.write_text("changed agent note\n")
        with patch.object(Path, "home", return_value=self.root), patch("builtins.print"):
            self.assertEqual(job._perform(Part.VAULT), 0)  # pyright: ignore[reportPrivateUsage]

        self.assertEqual(self.vault_git("rev-list", "--count", "HEAD"), "2")
        self.assertEqual(self.vault_git("show", "HEAD:showrunners/tools/unit.md"), phase_text.strip())
        self.assertEqual(self.vault_git("show", "HEAD:showrunners/tools/design.md"), "original design")
        self.assertEqual(self.vault_git("show", "HEAD:showrunners/tools/deleted-design.md"), "kept design")
        self.assertEqual(set(self.vault_git("status", "--porcelain", "--untracked-files=all").splitlines()), {
            "M  showrunners/tools/design.md", " D showrunners/tools/deleted-design.md",
            "?? showrunners/tools/personal.md", "?? showrunners/tools/disabled.md",
        })

    def test_a_hung_part_times_out_without_costing_a_parallel_part(self) -> None:
        script = self.root / "part.py"
        _ = script.write_text("import signal,sys\nif sys.argv[-1] == 'notes': signal.pause()\nprint('completed')\n")
        cadence = Schedule(1, 0.2)
        with patch.object(job, "__file__", str(script)), ThreadPoolExecutor() as pool:
            blocked = pool.submit(job.run_part, Part.NOTES, cadence, time.monotonic() + 2)
            healthy = pool.submit(job.run_part, Part.LOGINS, cadence, time.monotonic() + 2)
            good, bad = healthy.result(), blocked.result()
        self.assertEqual((good.outcome, good.exit_code, good.output.strip()), (job.Outcome.SUCCESS, 0, "completed"))
        self.assertEqual((bad.outcome, bad.exit_code), (job.Outcome.TIMED_OUT, 124))
        self.assertLess(bad.seconds, 2)
        [stop] = self.limit_stops()
        self.assertEqual((stop["limit"], stop["value"], stop["work"]),
                         ("agent_notes.conf parts.notes.timeout_seconds", 0.2, "agent-notes part notes ended"))

    def test_a_part_after_the_job_limit_records_the_job_limit(self) -> None:
        result = job.run_part(Part.QUOTA, Schedule(1, 300), time.monotonic() - 1)
        self.assertEqual((result.outcome, result.exit_code), (job.Outcome.TIMED_OUT, 124))
        [stop] = self.limit_stops()
        self.assertEqual((stop["limit"], stop["value"], stop["work"]),
                         ("agent_notes.conf job.timeout_seconds", settings().job.timeout_seconds,
                          "agent-notes part quota not started"))

    def limit_stops(self) -> list[dict[str, object]]:
        from scripts.lib import limit_stops

        text = (self.root / limit_stops.RECORD_NAME).read_text(encoding="utf-8")
        return [cast(dict[str, object], json.loads(line)) for line in text.splitlines()]

    def test_unexpected_part_exits_still_fail_the_job(self) -> None:
        script = self.root / "part.py"
        _ = script.write_text("raise SystemExit(2)\n")
        with patch.object(job, "__file__", str(script)), patch("sys.argv", ["agent-notes"]), patch("builtins.print"):
            self.assertEqual(job.main(), 1)

    def test_a_vault_without_note_paths_succeeds(self) -> None:
        with patch.object(Path, "home", return_value=self.root), patch.object(
                vault_commit, "git", return_value=subprocess.CompletedProcess[str]([], 0, stdout="")):
            self.assertEqual(job.perform(Part.VAULT), 0)

    def test_runtime_configuration_controls_each_parts_interval_and_deadline(self) -> None:
        _ = write_config_fixture(self.config, "parts.notes.timeout_seconds=0.5\n")
        self.assertEqual(settings().parts[Part.NOTES], Schedule(120, 0.5))
        def result(part: Part, _cadence: Schedule, _deadline: float) -> job.PartResult:
            return job.PartResult(part, job.Outcome.SUCCESS, 0, 0)
        with patch.object(job, "run_part", side_effect=result), patch.object(time, "time", return_value=1000):
            _ = job.run_job()
        from scripts.whoami import usage_store

        reset = datetime.fromtimestamp(1002, timezone.utc)
        usage_store.write({"spare@example.invalid": usage_store.StoredUsage(weekly=usage_store.StoredWindow(
            left=80, at=datetime.fromtimestamp(999, timezone.utc).isoformat(), resets=reset.isoformat()))})
        for tick, expected in ((1001, set[Part]()), (1002, {Part.NOTES, Part.QUOTA}), (1003, set[Part]())):
            with self.subTest(tick=tick), patch.object(job, "run_part", side_effect=result), patch.object(
                    time, "time", return_value=tick):
                self.assertEqual({r.part for r in job.run_job() if r.outcome is job.Outcome.SUCCESS}, expected)
        _ = usage_store.store_file().write_text("{", encoding="utf-8")
        with patch.object(job, "run_part", side_effect=result) as run, patch.object(time, "time", return_value=1004):
            _ = job.run_job()
            run.assert_not_called()
        intervals = "".join(f"parts.{part.value}.interval_seconds=1\n" for part in Part if part is not Part.VAULT_SAVE)
        _ = write_config_fixture(self.config, intervals + "parts.vault_save.interval_seconds=61\n")
        with patch.object(job, "run_part", side_effect=result) as run, patch.object(time, "time", return_value=1061):
            _ = job.run_job()
        self.assertEqual(run.call_count, len(Part))

    def test_vault_save_validates_interval(self) -> None:
        for invalid in (59, 3601):
            with self.subTest(interval=invalid):
                _ = write_config_fixture(self.config, f"parts.vault_save.interval_seconds={invalid}\n")
                result = settings().parts[Part.VAULT_SAVE]
                self.assertIsInstance(result, InvalidPartSchedule)
                assert isinstance(result, InvalidPartSchedule)
                self.assertIn(f"parts.vault_save.interval_seconds='{invalid}': outside range 60..3600", result.reason)
        _ = write_config_fixture(self.config, "parts.vault_save.interval_seconds=73\nparts.vault_save.timeout_seconds=150\n")
        with patch.object(job, "run_part") as run:
            def complete(part: Part, _cadence: Schedule, _deadline: float) -> job.PartResult:
                return job.PartResult(part, job.Outcome.SUCCESS, 0, 0)

            run.side_effect = complete
            with patch.object(time, "time", return_value=2000):
                _ = job.run_job()
            run.reset_mock()
            with patch.object(time, "time", return_value=2072):
                _ = job.run_job()
            run.assert_not_called()
            with patch.object(time, "time", return_value=2073):
                _ = job.run_job()
            run.assert_called_once()
            self.assertEqual(run.call_args.args[:2], (Part.VAULT_SAVE, Schedule(73, 150)))

    def test_an_invalid_part_schedule_leaves_other_parts_running(self) -> None:
        def launch(part: Part, _cadence: Schedule, _deadline: float) -> job.PartResult:
            return job.PartResult(part, job.Outcome.SUCCESS, 0, 0)

        for invalid in Part:
            with self.subTest(part=invalid):
                _ = write_config_fixture(self.config, job_config_fixture() + f"parts.{invalid.value}.interval_seconds=0\n")
                with (patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / invalid.value)}),
                      patch.object(job, "run_part", side_effect=launch) as run):
                    results = {result.part: result for result in job.run_job()}
                    forced = job.run_now(invalid)
                failed = results[invalid]
                self.assertEqual(failed.outcome, job.Outcome.FAILED)
                self.assertIn(f"[parts.{invalid.value}]", failed.output)
                self.assertEqual(forced, failed)
                self.assertEqual({part for part, result in results.items() if result.outcome is job.Outcome.SUCCESS},
                                 set(Part) - {invalid})
                self.assertEqual(run.call_count, len(Part) - 1)


if __name__ == "__main__":
    _ = unittest.main()

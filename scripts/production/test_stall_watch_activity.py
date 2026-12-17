"""Stall watch tests for activity."""
from __future__ import annotations

import hashlib
from contextlib import ExitStack
import json
import os
import subprocess
from time import monotonic as wall_monotonic
import unittest
from unittest import mock
from datetime import datetime
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo
from scripts.agents import detached_run_process, detached_run_record
from scripts.build_hold.build_hold_test_support import write_holder
from scripts.buildlog.test_holds import write_mac_block
from scripts.lib.test_models_registry import write_registry
from scripts.lib.test_hang_guard import LauncherHangGuard, TEST_HANG_GUARD_SECS
from scripts.production import staff
from scripts.production.staff_test_support import (
    fixture_member, fixture_runtime_id, showrunner_relationship, unit_membership,
)
from scripts.production import fake_unit_host
from scripts.herdr import pane_reader, herdr, worker_panes
from scripts.production import stall_watch
from scripts.production.session_pane import HerdrFailure
from scripts.hooks import context_usage
from scripts.whoami import usage_store
from scripts.whoami.agent_accounts import UsageReadOutcome
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lint.memory_test_support import UNREACHABLE_WAIT_FIXTURE, write_config_fixture
from scripts.production.stall_watch_test_support import (
    EDIT_PROMPT, MARKED_SLEEPER, PANE, START, StallWatchFixture, unit_session, setUpModule as setUpModule,
)


class StallWatchTests(StallWatchFixture):
    def configure_registered(self, runners: dict[str, list[tuple[str, str]]],
                             *, stall_minutes: int = 5) -> None:
        """As `configure`, and each unit's run records say the state given."""
        for units in runners.values():
            self.states.update(dict(units))
        self.configure({session: [unit for unit, _ in units] for session, units in runners.items()},
                       stall_minutes=stall_minutes)

    def test_blocked_turn_end_waits_for_a_new_unblocked_status(self) -> None:
        self.configure({"showrunner": ["unit-one"]}, stall_minutes=10)
        for status in ("— blocked: waiting on the showrunner: G1 clears\n",
                       "— blocked: the 96-hour measurement window closes\n"):
            with self.subTest(status=status):
                self.panes["unit-one"]["pane"] = status
                self.assertEqual(self.tick(START).returncode, 0)
                self.assertEqual(self.tick(START + 600).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.panes["unit-one"]["pane"] = status + "— holding: ready for next task\n"
                self.assertEqual(self.tick(START + 601).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 1201).returncode, 0)
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()},
                                 {"bump", "tell"})
                self.send_log.unlink()
                for path in self.state.glob("*.json"):
                    path.unlink()

    def write_context_usage(self, tokens: int, *, window: int = 300_000) -> None:
        """Write the test config and the most recent usage record."""
        _ = write_config_fixture(self.root / "context_usage.conf", "transcript.tail_bytes=524288\n")
        registry = self.root / "models.conf"
        _ = write_registry(registry, {"claude.context": {"default": str(window)}}, replace_sections=("claude.context",))
        self.environment["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "400k"
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        entries = [{"type": "assistant", "message": {"model": "claude-test-1", "usage": usage}}
                   for usage in ({"input_tokens": 400_000},
                                 {"input_tokens": tokens // 3, "cache_creation_input_tokens": tokens // 3,
                                  "cache_read_input_tokens": tokens - 2 * (tokens // 3),
                                  "output_tokens": 400_000})]
        _ = transcript.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
        os.utime(transcript, (START - 3600, START - 3600))

    def test_only_blocked_turns_bump_near_compaction_and_other_waits_reset_the_stretch(self) -> None:
        self.configure({"showrunner": ["unit-one"]}, stall_minutes=10)
        blocked = "— blocked: my context is full; it compacts on the next turn"
        window = 283_800
        trigger = context_usage.trigger_tokens(window)
        threshold = context_usage.handoff_threshold(window)
        self.assertEqual(trigger, 250_800)
        # Blocked turns wake at the threshold, the accounts reading, the trigger and above the trigger.
        for status, tokens in [(blocked, tokens) for tokens in (threshold, 245_621, trigger, trigger + 1)] + [
                (f"— {kind}: waiting", threshold) for kind in ("done", "gate", "decision")] + [
                ("— holding: until 18:00", threshold),
                ("— holding: your confirmed values until 18:00", threshold)]:
            with self.subTest(status=status, tokens=tokens):
                pane = f"● {status}\n"
                self.panes["unit-one"]["pane"] = pane
                self.write_context_usage(tokens, window=window)
                self.state.mkdir(exist_ok=True)
                path = self.watches["unit-one"].stretch_path
                stretch = stall_watch.Stretch(pane_hash=hashlib.sha256(pane.strip().encode()).hexdigest(), since=START - 601,
                    bump_sent=False, tell_sent=False, reported_status="")
                _ = path.write_text(json.dumps(stretch))
                self.assertEqual(self.tick(START).returncode, 0)
                wakes = status == blocked
                self.assertEqual(len(self.sent()), 2 if wakes else 0)
                self.assertEqual(self.tick(START + 600).returncode, 0)
                sent = self.sent()
                self.assertEqual(len(sent), 2 if wakes else 0)
                if not wakes:
                    self.assertEqual(sent, [])
                else:
                    tell, = [item for item in sent if item["key"].endswith(":tell")]
                    bump, = [item for item in sent if item["key"].endswith(":bump")]
                    self.assertEqual(bump["key"].rsplit(":", 1)[-1], "bump")
                    self.assertIn("204f532d-a97a-59e7-a6a7-caf86af3f5ee.sock", bump["to"])
                    self.assertEqual(tell["key"].rsplit(":", 1)[-1], "tell")
                    self.assertIn("54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock", tell["to"])
                    self.assertIn(f"Last status: {status}", tell["text"])
                saved = cast(stall_watch.Stretch, json.loads(path.read_text()))
                self.assertEqual(saved["since"], START - 601 if wakes else START + 600)
                self.assertEqual(saved["reported_status"], status if wakes else "")
                self.assertEqual(saved["bump_sent"], wakes)
                self.assertEqual(saved["tell_sent"], wakes)
                self.send_log.unlink(missing_ok=True)
                path.unlink()

    def test_pauses_and_external_owners_stay_quiet_even_at_the_compaction_wake(self) -> None:
        statuses = (
            "holding: paused until the showrunner says resume",
            "— holding: waiting on the showrunner",
            "● — holding: waiting for the user",
            "⏺ — holding: held on another unit",
            "— holding: waiting on another session",
            "— holding: waiting on session:peer-id",
            "— holding: waiting on typesafe",
            "— blocked: waiting on the showrunner",
        )
        self.configure({"showrunner": ["unit-one", "typesafe"]})
        # A peer may be absent from herdr; the production's live rows still name its owner.
        window = 300_000
        threshold = context_usage.handoff_threshold(window)
        for tokens in (threshold - 1, threshold):
            for status in statuses:
                with self.subTest(status=status, tokens=tokens):
                    self.panes["unit-one"]["pane"] = status + "\n"
                    self.write_context_usage(tokens, window=window)
                    for at in (START, START + 3600):
                        result = self.tick(at)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(self.sent(), [])
                        path, = self.state.glob("*.json")
                        stretch = cast(stall_watch.Stretch, json.loads(path.read_text()))
                        self.assertEqual(stretch["since"], at)
                        self.assertFalse(stretch["bump_sent"])
                        self.assertFalse(stretch["tell_sent"])

    def test_latest_transcript_wait_on_natedev_overrides_a_stale_pane(self) -> None:
        _ = showrunner_relationship("natedev")
        self.panes["unit-one"]["pane"] = "— holding: waiting on the second blind code reviewer\n"
        transcript = self.projects / "project/204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        waiting = "— holding: no job: waiting on natedev for the next assignment"
        _ = transcript.write_text(json.dumps(self.said({"type": "text", "text": waiting})) + "\n")
        os.utime(transcript, (START - 3600, START - 3600))
        for at in (START, START + 600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.sent(), [])
        # An actual new assignment still recovers if its own work stops.
        _ = transcript.write_text(json.dumps(self.said({"type": "tool_use", "name": "Bash"})) + "\n")
        os.utime(transcript, (START - 3600, START - 3600))
        self.panes["unit-one"]["pane"] = PANE
        self.assertEqual(self.tick(START + 601).returncode, 0)
        self.assertEqual(self.tick(START + 901).returncode, 0)
        tell, = [item for item in self.sent() if item["key"].endswith(":tell")]
        self.assertIn("Last status: none on screen", tell["text"])
        self.assertEqual(len(self.sent()), 2)

    def test_a_resumed_holding_unit_gets_a_fresh_idle_stretch_before_its_bump(self) -> None:
        cases = (
            ("holding: paused until the showrunner says resume\n", "", "waiting"),
            ("holding: waiting on the unit tests\nLogin reached its time limit\n",
             "unit-one: the Claude login reached its time limit and needs /login.", "login limit"),
            ("holding: waiting on the unit tests\nLogin reached its time limit\n", "", "fresh"),
            ("● Login reached its time limit · Please run /login\n"
             + "❯ You were moved from claude4 to claude2.\n● The gate is running.\n", "", "resumed"),
            ("holding: waiting on the unit tests\nLogin reached its time limit\n", "", "restarted"),
            (PANE, "", "missing transcript"),
        )
        for pane, notice, decision in cases:
            with self.subTest(decision=decision):
                self.send_log.unlink(missing_ok=True)
                self.watches["unit-one"].stretch_path.unlink(missing_ok=True)
                (self.root / "usage.json").unlink(missing_ok=True)
                self.panes["unit-one"]["pane"] = pane
                transcript = self.projects / "project" / f"{unit_session('unit-one')}.jsonl"
                _ = transcript.write_text("{}\n")
                os.utime(transcript, (START - 3600, START - 3600))
                record_path = self.sessions / f"{self.panes['unit-one']['pid']}.json"
                record = cast(dict[str, object], json.loads(record_path.read_text()))
                _ = record.pop("startedAt", None)
                error = stall_watch.TranscriptEntry(type="assistant", isApiErrorMessage=True,
                    timestamp=datetime.fromtimestamp(START - 60, ZoneInfo("UTC")).isoformat(),
                    message={"content": [{"type": "text", "text": "Login reached its time limit · Please run /login"}]})
                if decision != "waiting":
                    _ = transcript.write_text(json.dumps(error) + "\n")
                    os.utime(transcript, (START - 60, START - 60))
                if decision == "restarted":
                    record["startedAt"] = (START - 30) * 1000
                _ = record_path.write_text(json.dumps(record))
                if decision in ("fresh", "resumed", "restarted", "missing transcript"):
                    if decision == "resumed":
                        with transcript.open("a") as output:
                            _ = output.write(json.dumps({**self.said({"type": "text", "text": "The gate is running."}),
                                "timestamp": datetime.fromtimestamp(START - 2, ZoneInfo("UTC")).isoformat()}) + "\n")
                        os.utime(transcript, (START - 2, START - 2))
                    at = datetime.fromtimestamp(START - (1 if decision == "fresh" else 120), ZoneInfo("UTC")).isoformat()
                    _ = (self.root / "usage.json").write_text(json.dumps({
                        "_directory_logins": {usage_store.directory_key("Claude", str(self.root / ".claude")):
                                              "fixture@example.invalid"},
                        "fixture@example.invalid": {"read_outcome": UsageReadOutcome.OK,
                                                     "weekly": {"left": 50, "resets": "", "at": at}},
                    }))
                    if decision == "missing transcript":
                        transcript.unlink()
                        (self.root / "usage.json").unlink()
                    result = self.tick(START)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("inspected showrunner/unit-one: fresh", result.stdout)
                    self.assertEqual(self.sent(), [])
                    self.assertEqual(self.tick(START + 300).returncode, 0)
                    resumed = self.sent()
                    self.assertEqual(len(resumed), 2)
                    self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in resumed}, {"bump", "tell"})
                    tell = next(item for item in resumed if item["key"].endswith(":tell"))
                    self.assertIn("nothing running; bumped", tell["text"])
                    continue
                notices = [notice] if notice else []
                for at in (START, START + 60, START + 90, START + 120, START + 3600):
                    if notice:
                        self.panes["unit-one"]["pane"] = PANE if at == START + 60 else pane
                        if at == START + 90:
                            saved = self.watches["unit-one"].stretch_path.read_bytes()
                            with mock.patch.object(stall_watch, "lines_from_end", side_effect=OSError("fixture read failed")):
                                result = self.tick(at)
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertEqual(self.watches["unit-one"].stretch_path.read_bytes(), saved)
                            self.assertEqual([item["text"] for item in self.sent()], notices)
                            continue
                    result = self.tick(at)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(f"inspected showrunner/unit-one: {decision}", result.stdout)
                    self.assertEqual([item["text"] for item in self.sent()], notices)
                if notice:
                    tell, = self.sent()
                    self.assertTrue(tell["key"].endswith(":tell"))
                    self.assertEqual(tell["to"], f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}")
                    good_read = datetime.fromtimestamp(START + 3600, ZoneInfo("UTC")).isoformat()
                    for offset, outcome in ((0.1, UsageReadOutcome.OK), (0.2, UsageReadOutcome.RATE_LIMITED_429)):
                        with self.subTest(usage_outcome=outcome):
                            _ = (self.root / "usage.json").write_text(json.dumps({
                                "_directory_logins": {usage_store.directory_key("Claude", str(self.root / ".claude")):
                                                      "fixture@example.invalid"},
                                "fixture@example.invalid": {"read_outcome": outcome,
                                                             "weekly": {"left": 50, "resets": "", "at": good_read}},
                            }))
                            result = self.tick(START + 3600 + offset)
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertEqual([item["text"] for item in self.sent()], notices)
                            saved_stretch = cast(stall_watch.Stretch, json.loads(self.watches["unit-one"].stretch_path.read_text()))
                            self.assertNotIn("login_since", saved_stretch)
                self.panes["unit-one"]["pane"] = pane + "holding: waiting on the unit tests\n"
                if notice:
                    _ = transcript.write_text(json.dumps(self.said({"type": "text", "text": "I resumed the unit tests."})) + "\n")
                    os.utime(transcript, (START + 3601, START + 3601))
                self.assertEqual(self.tick(START + 3601).returncode, 0)
                self.assertEqual([item["text"] for item in self.sent()], notices)
                self.assertEqual(self.tick(START + 3901).returncode, 0)
                resumed = self.sent()[len(notices):]
                self.assertEqual(len(resumed), 2)
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in resumed}, {"bump", "tell"})
                if notice:
                    error["timestamp"] = datetime.fromtimestamp(START + 4200, ZoneInfo("UTC")).isoformat()
                    _ = transcript.write_text(json.dumps(error) + "\n")
                    self.panes["unit-one"]["pane"] = PANE
                    for at in (START + 4200, START + 7800):
                        self.assertEqual(self.tick(at).returncode, 0)
                        login_notices = [item for item in self.sent() if item["text"] == notice]
                        self.assertEqual(len(login_notices), 2)
                        self.assertNotEqual(login_notices[0]["key"], login_notices[1]["key"])

    def test_status_vocabulary_is_reread_without_restarting_the_watcher(self) -> None:
        self.panes["unit-one"]["pane"] = "holding: budget nap\n"
        self.assertEqual(self.tick(START).returncode, 0)
        _ = self.watch_settings(prompt_grace_seconds="0", paused_status_pattern=r"\bbudget nap\b")
        self.assertEqual(self.tick(START + 300).returncode, 0)
        self.assertEqual(self.sent(), [])
        _ = self.watch_settings(prompt_grace_seconds="0")
        self.assertEqual(self.tick(START + 301).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.tick(START + 601).returncode, 0)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})

    def test_a_unit_with_a_pause_record_gets_no_bump_and_no_tell(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.current_session == unit_session("unit-one"))
        _ = staff.pause(str(row.id), "fixture pause")
        self.assertEqual(self.tick(START).returncode, 0)
        result = self.tick(START + 3600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("inspected showrunner/unit-one: paused", result.stdout)
        self.assertEqual(self.sent(), [])

    def test_a_paused_turn_end_in_the_transcript_also_prevents_bumps(self) -> None:
        self.compacted(self.said({"type": "text", "text": "holding: paused until the showrunner says resume"}))
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 3600).returncode, 0)
        self.assertEqual(self.sent(), [])

    def test_missing_watch_status_patterns_recover_from_committed_config(self) -> None:
        git_environment = fixture_git_environment(self.root)
        _ = subprocess.run(["git", "-C", str(self.root), "init", "-q"], env=git_environment, check=True,
                           capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        _ = commit_repository(self.root, "Save the watch configuration", "stall_watch.conf", env=git_environment)
        configuration = self.root / "stall_watch.conf"
        missing = ("paused_status_pattern=", "external_wait_pattern=", "external_owner_pattern=")
        _ = configuration.write_text("".join(
            line for line in configuration.read_text().splitlines(keepends=True) if not line.startswith(missing)))
        status = "holding: paused until the showrunner says resume"
        with mock.patch.dict(os.environ, self.environment):
            self.assertTrue(stall_watch.status_defers_bump(status, (), ()))
            self.assertFalse(stall_watch.status_defers_bump("holding: waiting on tests", (), ()))
        self.panes["unit-one"]["pane"] = status + "\n"
        for at in (START, START + 3600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("invalid status rule", result.stderr)
        self.assertEqual(self.sent(), [])

    def test_an_invalid_status_rule_reports_the_problem_without_bumping(self) -> None:
        self.panes["unit-one"]["pane"] = "holding: paused until the showrunner says resume\n"
        _ = self.watch_settings(prompt_grace_seconds="0", paused_status_pattern="[")
        for at in (START, START + 3600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("no bump: invalid status rule", result.stderr)
            self.assertEqual(self.sent(), [])

    def test_an_own_worker_wait_recovers_after_the_worker_stops_without_a_status_change(self) -> None:
        for status in ("holding: waiting on the Codex writer for ticket 49",
                       "holding: waiting on the Codex worker for ticket 49",
                       "holding: waiting on the reviewer",
                       "holding: waiting on the tests"):
            with self.subTest(status=status):
                self.panes["unit-one"]["pane"] = status + "\n"
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.send_log.unlink(missing_ok=True)
                # The recording ps fixture models the unit's worker launcher, then its termination.
                director_pid = self.unit_one_pid
                self.process_rows.append(f"{director_pid + 1} {director_pid} bash scripts/agents/agent_bg.sh running")
                for at in (START, START + 300):
                    result = self.tick(at)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.sent(), [])
                path, = self.state.glob("*.json")
                stretch = cast(stall_watch.Stretch, json.loads(path.read_text()))
                self.assertEqual(stretch["since"], START + 300)
                self.assertFalse(stretch["bump_sent"])
                self.assertFalse(stretch["tell_sent"])
                _ = self.process_rows.pop()
                self.assertEqual(self.tick(START + 301).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 601).returncode, 0)
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
                self.assertEqual(len(self.sent()), 2)
                tell = next(item for item in self.sent() if item["key"].endswith(":tell"))
                self.assertIn(f"Last status: {status}", tell["text"])

    def test_malformed_owner_captures_preserve_other_units_and_pending_deliveries(self) -> None:
        self.configure({"showrunner": ["unit-one", "bad", "following"]})
        _ = self.unit("bad")
        _ = self.unit("following")
        for name in ("unit-one", "following"):
            self.panes[name]["pane"] = PANE
        self.panes["bad"]["pane"] = "holding: waiting on the showrunner\n"
        for pattern in (r"\bwaiting\b(?P<owner>never)?", r"\bwaiting\b(?P<owner>)", r"\bwaiting\b"):
            with self.subTest(pattern=pattern):
                _ = self.watch_settings(prompt_grace_seconds="0", external_wait_pattern=pattern)
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.send_log.unlink(missing_ok=True)
                for at in (START, START + 300):
                    result = self.tick(at)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("bad: no bump: invalid status rule", result.stderr)
                    self.assertIn("external_wait_pattern must capture a nonempty owner", result.stderr)
                sent = self.sent()
                self.assertEqual(len(sent), 4)
                self.assertEqual({item["to"] for item in sent if item["key"].endswith(":bump")},
                                 {f"uds:{self.root / (unit_session(name) + '.sock')}"
                                  for name in ("unit-one", "following")})
                self.assertEqual(len([item for item in sent if item["key"].endswith(":tell")]), 2)

    def test_a_waiting_unit_below_compaction_stays_quiet_and_resets_its_stretch(self) -> None:
        self.configure({"showrunner": ["unit-one"]}, stall_minutes=10)
        pane = "● — blocked: my context is full; it compacts on the next turn\n"
        self.panes["unit-one"]["pane"] = pane
        window = 300_000
        self.write_context_usage(context_usage.handoff_threshold(window) - 1, window=window)
        self.environment["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "250000"
        self.write_panes()
        cmdline = Path(self.environment["HERDR_PROC"]) / str(self.unit_one_pid) / "cmdline"
        _ = cmdline.write_bytes(b"claude\0--autocompact\x00300000\0")
        self.state.mkdir(exist_ok=True)
        path = self.watches["unit-one"].stretch_path
        stretch = stall_watch.Stretch(pane_hash=hashlib.sha256(pane.strip().encode()).hexdigest(), since=START - 601,
                                      bump_sent=False, tell_sent=False, reported_status="")
        _ = path.write_text(json.dumps(stretch))
        for at in (START, START + 600):
            self.assertEqual(self.tick(at).returncode, 0)
            self.assertEqual(self.sent(), [])
            path, = self.state.glob("*.json")
            stretch = cast(stall_watch.Stretch, json.loads(path.read_text()))
            self.assertEqual(stretch["since"], at)
            self.assertFalse(stretch["bump_sent"])
            self.assertFalse(stretch["tell_sent"])
            self.assertEqual(stretch["reported_status"], "")

    def test_a_compacted_waiting_unit_does_not_wake_from_its_discarded_usage(self) -> None:
        self.panes["unit-one"]["pane"] = "— blocked: my context is full; it compacts on the next turn\n"
        self.write_context_usage(context_usage.trigger_tokens(300_000))
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        with transcript.open("a") as file:
            _ = file.write(json.dumps({"type": "system", "compactMetadata": {"postTokens": 1000}}) + "\n")
        os.utime(transcript, (START - 3600, START - 3600))
        for at in (START, START + 600):
            self.assertEqual(self.tick(at).returncode, 0)
            self.assertEqual(self.sent(), [])
            path, = self.state.glob("*.json")
            stretch = cast(stall_watch.Stretch, json.loads(path.read_text()))
            self.assertEqual(stretch["since"], at)

    def test_one_line_blocked_reply_supersedes_older_holding_with_either_bullet(self) -> None:
        for bullet in ("●", "⏺"):
            with self.subTest(bullet=bullet):
                self.panes["unit-one"]["pane"] = (
                    "  — holding: waiting on the Codex writer for ticket 49\n"
                    + f"{bullet} — blocked: waiting on the showrunner: sync\n")
                for at in (START, START + 300, START + 600):
                    self.assertEqual(self.tick(at).returncode, 0)
                    self.assertEqual(self.sent(), [])
                    path, = self.state.glob("*.json")
                    stretch = cast(stall_watch.Stretch, json.loads(path.read_text()))
                    self.assertEqual(stretch["since"], at)
                    self.assertFalse(stretch["bump_sent"])
                    self.assertFalse(stretch["tell_sent"])
                    self.assertEqual(stretch["reported_status"], "")

    def test_a_queued_or_repeat_held_idle_notice_is_sent_once(self) -> None:
        replies = (("QUEUED: unit-one: deadline passed while waiting for the conversation lock, so it is kept for it", 1),
                   ("HELD: repeat guard: copy 2 held; owner notice queued", 4))
        for reply, status in replies:
            with self.subTest(reply=reply):
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.send_log.unlink(missing_ok=True)
                self.environment["STALL_TEST_NOTICE_SEND_REPLY"] = reply
                self.environment["STALL_TEST_NOTICE_SEND_STATUS"] = str(status)
                self.panes["unit-one"]["pane"] = "  — holding: waiting on the Codex writer for ticket 49\n"
                for at in (START, START + 300, START + 600, START + 900):
                    self.assertEqual(self.tick(at).returncode, 0)
                sent = self.sent()
                self.assertEqual(sorted(item["key"].rsplit(":", 1)[-1] for item in sent), ["bump", "tell"])
                path, = self.state.glob("*.json")
                stretch = stall_watch.saved_stretch(path)
                self.assertTrue(stretch["bump_sent"])
                self.assertTrue(stretch["tell_sent"])

    def test_one_line_own_holding_reply_resets_reported_stretch_and_bumps_without_bullet(self) -> None:
        old = "— holding: waiting on the Codex writer for ticket 49"
        self.panes["unit-one"]["pane"] = f"  {old}\n"
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 300).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        path, = self.state.glob("*.json")
        stretch = cast(stall_watch.Stretch, json.loads(path.read_text()))
        self.assertEqual(stretch["reported_status"], old)
        status = "— holding: ready for next task"
        self.panes["unit-one"]["pane"] += f"● {status}\n"
        self.assertEqual(self.tick(START + 301).returncode, 0)
        stretch = cast(stall_watch.Stretch, json.loads(path.read_text()))
        self.assertEqual(stretch["since"], START + 301)
        self.assertFalse(stretch["bump_sent"])
        self.assertFalse(stretch["tell_sent"])
        self.assertEqual(stretch["reported_status"], "")
        self.assertEqual(self.tick(START + 600).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual(self.tick(START + 601).returncode, 0)
        self.assertEqual(len(self.sent()), 4)
        tell = next(item for item in self.sent()[2:] if item["key"].endswith(":tell"))
        self.assertTrue(tell["text"].endswith(f"Last status: {status}"))
        self.assertNotIn("●", tell["text"])
        stretch = cast(stall_watch.Stretch, json.loads(path.read_text()))
        self.assertEqual(stretch["reported_status"], status)

    def test_turn_end_words_inside_sentences_do_not_match(self) -> None:
        for line in ("● I was holding: on the user", "※ recap: the unit said — holding: on the user"):
            with self.subTest(line=line):
                self.assertIsNone(stall_watch.TURN_END.search(line))

    def test_gate_turn_end_waits_until_a_later_holding_status_stalls(self) -> None:
        self.configure({"showrunner": ["unit-one"]}, stall_minutes=10)
        for status in ("— gate: the user runs the Mac Claude go-live and controls at a Mac terminal\n",
                       "gate: the user runs the Mac Claude go-live and controls at a Mac terminal\n"):
            with self.subTest(status=status):
                self.panes["unit-one"]["pane"] = status
                self.assertEqual(self.tick(START).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 600).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.panes["unit-one"]["pane"] = status + "— holding: ready for next task\n"
                self.assertEqual(self.tick(START + 601).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 1200).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 1201).returncode, 0)
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()},
                                 {"bump", "tell"})
                self.send_log.unlink(missing_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()

    def test_decision_turn_end_waits_until_a_later_holding_status_stalls(self) -> None:
        self.configure({"showrunner": ["unit-one"]}, stall_minutes=10)
        for status in ("— decision: the user chooses whether to proceed\n",
                       "decision: the user chooses whether to proceed\n"):
            with self.subTest(status=status):
                self.panes["unit-one"]["pane"] = status
                self.assertEqual(self.tick(START).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 600).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.panes["unit-one"]["pane"] = status + "— holding: ready for next task\n"
                self.assertEqual(self.tick(START + 601).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 1200).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 1201).returncode, 0)
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()},
                                 {"bump", "tell"})
                self.send_log.unlink(missing_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()

    def compacted(self, *entries: dict[str, object]) -> None:
        """The pane after an idle compaction, and a transcript whose last turn holds `entries`."""
        self.panes["unit-one"]["pane"] = "✻ Conversation compacted (ctrl+o for history)\n"
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        after = [{"type": "system", "subtype": "compact_boundary"},
                 {"type": "user", "message": {"content": "summary: the unit was holding: on the user"}},
                 {"type": "attachment"}]
        _ = transcript.write_text("".join(json.dumps(entry) + "\n" for entry in (*entries, *after)))
        os.utime(transcript, (START - 3600, START - 3600))

    @staticmethod
    def said(*blocks: dict[str, str]) -> dict[str, object]:
        return {"type": "assistant", "message": {"content": list(blocks)}}

    def test_a_compacted_pane_reads_a_blocked_turn_end_from_the_transcript(self) -> None:
        peer_prompt: dict[str, object] = {
            "type": "user", "message": {"content": "Peer update: the Ghostty check remains blocked."}}
        peer_result: dict[str, object] = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "peer-call", "content": "Peer update sent."}]}}
        for peer_entries in ([],
                             [peer_prompt, self.said({"type": "text", "text": "—"})],
                             [peer_prompt,
                              self.said({"type": "tool_use", "name": "Bash", "id": "peer-call"}),
                              peer_result,
                              self.said({"type": "text", "text": " \n—\n "})]):
            with self.subTest(peer_entries=peer_entries):
                self.send_log.unlink(missing_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.compacted(self.said({"type": "text", "text": "Ready for the check."}),
                               self.said({"type": "thinking", "thinking": ""}),
                               self.said({"type": "text", "text": "Waiting.\n\n— blocked: the user's Ghostty check"}),
                               *peer_entries)
                if peer_entries:
                    self.panes["unit-one"]["pane"] = "— holding: waiting on the tests\n"
                self.assertEqual(self.tick(START).returncode, 0)
                self.assertEqual(self.tick(START + 3600).returncode, 0)
                self.assertEqual(self.sent(), [])

    def test_a_compacted_pane_bumps_when_the_transcript_names_own_work_or_went_on(self) -> None:
        peer_prompt: dict[str, object] = {"type": "user", "message": {"content": [
            {"type": "text", "text": "Peer update: the Ghostty check remains blocked."}]}}
        for last, status in (([self.said({"type": "text", "text": "— holding: waiting on the tests"})],
                              "— holding: waiting on the tests"),
                             ([self.said({"type": "text", "text": "— blocked: the user's Ghostty check"}),
                               self.said({"type": "tool_use", "name": "Bash"})], "none on screen"),
                             ([self.said({"type": "text", "text": "— blocked: the user's Ghostty check"}),
                               self.said({"type": "text", "text": "I continue the tests."}),
                               self.said({"type": "text", "text": "—"})], "none on screen"),
                             ([self.said({"type": "text", "text": "— blocked: the user's Ghostty check"}),
                               self.said({"type": "text", "text": "—"}),
                               self.said({"type": "tool_use", "name": "Bash"})], "none on screen"),
                             ([self.said({"type": "text", "text": "— blocked: the user's Ghostty check"}),
                               self.said({"type": "tool_use", "name": "Bash"}),
                               peer_prompt,
                               self.said({"type": "text", "text": "—"})], "none on screen")):
            with self.subTest(status=status):
                self.compacted(*last)
                self.assertEqual(self.tick(START).returncode, 0)
                self.assertEqual(self.tick(START + 300).returncode, 0)
                tell = next(item for item in self.sent() if item["key"].endswith(":tell"))
                self.assertIn(f"Last status: {status}", tell["text"])
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()},
                                 {"bump", "tell"})
                self.send_log.unlink()
                for path in self.state.glob("*.json"):
                    path.unlink()

    def test_holding_statuses_log_each_pass_without_any_delivery(self) -> None:
        _ = (self.root / "build_targets.conf").write_text(
            "targets=natedev,mac\npinned_targets=hana-gpu\nkind.natedev=local\nplatform.natedev=linux\n"
            + "kind.mac=ssh\nplatform.mac=macos\nsettings.mac=mac_test.conf\n" + UNREACHABLE_WAIT_FIXTURE)
        (self.root / "mac_test.conf").touch()
        mac_state = self.root / "mac-state"
        self.environment["MAC_TEST_STATE_DIR"] = str(mac_state)
        cases = (
            ("— holding: no work until the showrunner restarts it on your word", "", True),
            ("holding: waiting on your confirmed values", "", True),
            ("— holding: waiting for the fps hold release", "natedev", True),
            ("holding: the build hold ended; waiting for my tests", "natedev", False),
            ("holding: waiting for the build hold log", "natedev", False),
            ("— holding: waiting on the natedev hold release", "mac", False),
            ("— holding: waiting on the hana-gpu hold release", "mac", False),
        )
        for status, held_target, holding in cases:
            with self.subTest(status=status):
                holders = Path(self.environment["BUILD_HOLD_DIR"])
                holder = holders / "fps"
                for path in (holder, mac_state / "block.json", self.send_log):
                    path.unlink(missing_ok=True)
                if held_target == "natedev":
                    holders.mkdir(exist_ok=True)
                    _ = write_holder(holders, "fps", "2026-10-06T18:59:00+00:00", "Build tests")
                if held_target == "mac":
                    with mock.patch.dict(os.environ, {"MAC_TEST_STATE_DIR": str(mac_state)}):
                        write_mac_block(datetime.fromisoformat("2026-10-06T18:59:00+00:00"))
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.panes["unit-one"]["pane"] = status + "\n"
                for at in (START, START + 300, START + 600):
                    result = self.tick(at)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    if holding and at >= START + 300:
                        self.assertIn("inspected showrunner/unit-one: holding", result.stdout)
                        self.assertEqual(self.sent(), [])
                        path = self.watches["unit-one"].stretch_path
                        self.assertFalse(stall_watch.saved_stretch(path)["tell_sent"])
                        self.assertFalse(stall_watch.saved_stretch(path)["bump_sent"])
                if held_target == "natedev" and holding:
                    holder.unlink()
                    result = self.tick(START + 601)
                    self.assertEqual(result.returncode, 0, result.stderr)
                if held_target:
                    sent = self.sent()
                    self.assertEqual(len(sent), 2)
                    self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in sent}, {"bump", "tell"})

    def test_own_work_order_and_own_names_do_not_hold_the_unit(self) -> None:
        self.configure({"showrunner": ["unit-one"], "sdlc": ["style"]})
        for status in ("— holding: … until the Codex worker work order goes out",
                       "holding: waiting on unit-one",
                       "holding: waiting on label-of-unit-one",
                       "holding: waiting on different-remote-name",
                       "— holding: waiting on the style review"):
            with self.subTest(status=status):
                self.send_log.unlink(missing_ok=True)
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.panes["unit-one"]["pane"] = status + "\n"
                for at in (START, START + 300, START + 600):
                    result = self.tick(at)
                    self.assertEqual(result.returncode, 0, result.stderr)
                sent = self.sent()
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in sent}, {"bump", "tell"})
                self.assertEqual(len(sent), 2)
                tell, = [item for item in sent if item["key"].endswith(":tell")]
                self.assertEqual(tell["text"],
                                 f"unit-one idle since 12:00 PDT, nothing running; bumped. Last status: {status}")

    def test_holding_names_a_peer_or_showrunner_anywhere_in_the_line(self) -> None:
        self.configure({"showrunner": ["unit-one", "typesafe"]})
        _ = showrunner_relationship("sdlc")
        row = unit_membership("showrunner", "unit-one")
        peer_row = unit_membership("showrunner", "typesafe")
        cases = (
            ("showrunner", "holding: typesafe must provide the next result", "holding"),
            ("showrunner", "holding: showrunner must provide the next result", "holding"),
            ("natedev", "— holding: waiting on sdlc's message that the result is ready", "waiting"),
        )
        for production, status, decision in cases:
            with self.subTest(production=production, status=status):
                owner = showrunner_relationship(production)
                _ = staff.move(row.id, staff.ReportsTo(owner.id))
                _ = staff.move(peer_row.id, staff.ReportsTo(owner.id))
                self.configure({production: ["unit-one", "typesafe"]})
                _ = self.record_session(os.getpid(), owner.current_session, production)
                self.send_log.unlink(missing_ok=True)
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.panes["unit-one"]["pane"] = status + "\n"
                for at in (START, START + 300, START + 600):
                    result = self.tick(at)
                    self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.sent(), [])
                self.assertIn(f"inspected {production}/unit-one: {decision}", result.stdout)

    def test_own_shown_label_in_a_shared_session_does_not_hold_the_unit(self) -> None:
        self.panes["unit-one"].update(session="agents", label="build-unit",
                                      pane="holding: build-unit must dispatch its order\n")
        for at in (START, START + 300, START + 600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
        self.assertEqual(len(self.sent()), 2)
        calls = fake_unit_host.calls(self.environment)
        self.assertEqual(calls.count(["--session", "agents", "pane", "list"]), 3)

    def test_failed_label_read_keeps_the_permission_prompt_path(self) -> None:
        self.panes["unit-one"].update(session="agents", label="build-unit", agent_status="blocked", pane=EDIT_PROMPT)
        with mock.patch.object(pane_reader.HerdrReader, "panes", side_effect=HerdrFailure("fixture labels unavailable")):
            for at in (START, START + 60, START + 120):
                result = self.tick(at)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr.count("stall-watch: agents: pane labels unavailable"), 1, result.stderr)
        self.assertEqual(len(self.prompt_notices()), 1)
        alert, = self.prompt_followups()
        self.assertEqual(alert["text-id"], "stall_watch.permission_prompt")
        self.assertEqual(alert["to"], "user")
        self.assertTrue(self.prompt_state().exists())
        self.assertFalse(any(item["key"].endswith(":bump") for item in self.sent()))

    def test_a_multiword_own_label_does_not_hold_the_unit(self) -> None:
        self.panes["unit-one"].update(session="agents", label="build-unit director",
                                      pane="holding: build-unit director must dispatch its order\n")
        for at in (START, START + 300, START + 600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
        self.assertEqual(len(self.sent()), 2)

    def test_peer_occurrences_count_only_outside_complete_own_names(self) -> None:
        cases = (
            ("build-unit", "build-unit director", "build-unit director", True, True),
            ("build-unit director", "build-unit", "build-unit director", False, False),
            ("build-unit director", "build-unit", "build-unit director needs results from build-unit", True, False),
        )
        for own, peer, text, outside, deferred in cases:
            with self.subTest(own=own, peer=peer, text=text), mock.patch.dict(os.environ, self.environment):
                self.assertEqual(stall_watch.holding_names_outside(f"holding: {text}", (peer,), (own,)), outside)
                self.assertEqual(stall_watch.status_defers_bump(f"holding: waiting on {text}", (peer,), (own,)),
                                 deferred)

    def test_session_addresses_hold_only_when_they_name_another_session(self) -> None:
        for address in ("session:peer-id", f"session:{unit_session('unit-one')}"):
            for suffix in ("", "."):
                with self.subTest(address=address, suffix=suffix):
                    with mock.patch.dict(os.environ, self.environment):
                        self.assertEqual(stall_watch.status_defers_bump(
                            f"holding: waiting on {address}{suffix}", (), (f"session:{unit_session('unit-one')}",)),
                            address == "session:peer-id")
                    self.send_log.unlink(missing_ok=True)
                    self.state.mkdir(exist_ok=True)
                    for path in self.state.glob("*.json"):
                        path.unlink()
                    status = f"holding: results must arrive from {address}{suffix}"
                    self.panes["unit-one"]["pane"] = status + "\n"
                    for at in (START, START + 300, START + 600):
                        result = self.tick(at)
                        self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()},
                                     set() if address == "session:peer-id" else {"bump", "tell"})
                    if address != "session:peer-id":
                        tell, = [item for item in self.sent() if item["key"].endswith(":tell")]
                        self.assertIn("nothing running; bumped", tell["text"])

    def test_waiting_on_user_interface_tests_does_not_defer_a_bump(self) -> None:
        self.panes["unit-one"]["pane"] = "holding: waiting on user-interface tests\n"
        for at in (START, START + 300, START + 600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
        self.assertEqual(len(self.sent()), 2)

    def test_hyphenated_own_work_words_do_not_name_an_outside_party(self) -> None:
        self.panes["unit-one"]["pane"] = "holding: my user-interface tests and your-own tests must finish\n"
        for at in (START, START + 300, START + 600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
        self.assertEqual(len(self.sent()), 2)

    def test_a_sentence_period_ends_a_peer_name_but_a_version_suffix_does_not(self) -> None:
        self.configure({"showrunner": ["unit-one", "typesafe"]})
        for suffix in (".", ".v2"):
            with self.subTest(suffix=suffix):
                self.send_log.unlink(missing_ok=True)
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.panes["unit-one"]["pane"] = f"holding: results must arrive from typesafe{suffix}\n"
                for at in (START, START + 300, START + 600):
                    result = self.tick(at)
                    self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()},
                                 set() if suffix == "." else {"bump", "tell"})
                if suffix != ".":
                    tell, = [item for item in self.sent() if item["key"].endswith(":tell")]
                    self.assertIn("nothing running; bumped", tell["text"])

    def test_a_sentence_period_ends_the_units_own_shown_label(self) -> None:
        self.panes["unit-one"].update(session="agents", label="metrics", pane="holding: metrics.\n")
        for at in (START, START + 300, START + 600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
        self.assertEqual(len(self.sent()), 2)

    def test_a_wait_on_own_name_with_extra_spaces_bumps_without_a_status_error(self) -> None:
        self.panes["unit-one"]["pane"] = "holding: waiting on  unit-one\n"
        for at in (START, START + 300, START + 600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("invalid status rule", result.stderr)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
        self.assertEqual(len(self.sent()), 2)

    def test_holding_party_vocabulary_is_read_at_use(self) -> None:
        self.panes["unit-one"]["pane"] = "holding: the executive must approve the result\n"
        self.assertEqual(self.tick(START).returncode, 0)
        _ = self.watch_settings(prompt_grace_seconds="0", holding_party_pattern=r"\bexecutive\b")
        self.assertEqual(self.tick(START + 300).returncode, 0)
        self.assertEqual(self.sent(), [])
        _ = self.watch_settings(prompt_grace_seconds="0")
        self.assertEqual(self.tick(START + 301).returncode, 0)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})

    def test_holding_then_idle_in_the_same_stretch_keeps_the_bump_and_tell(self) -> None:
        self.panes["unit-one"]["pane"] = "holding: the executive must approve the result\n"
        _ = self.watch_settings(prompt_grace_seconds="0", holding_party_pattern=r"\bexecutive\b")
        for at in (START, START + 300, START + 600):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
        path = self.watches["unit-one"].stretch_path
        held = stall_watch.saved_stretch(path)
        self.assertEqual(self.sent(), [])
        self.assertFalse(held["tell_sent"])
        self.assertFalse(held["bump_sent"])
        _ = self.watch_settings(prompt_grace_seconds="0")
        result = self.tick(START + 601)
        self.assertEqual(result.returncode, 0, result.stderr)
        sent = self.sent()
        self.assertEqual(len(sent), 2)
        bump, = [item for item in sent if item["key"].endswith(":bump")]
        tell, = [item for item in sent if item["key"].endswith(":tell")]
        self.assertIn("204f532d-a97a-59e7-a6a7-caf86af3f5ee.sock", bump["to"])
        self.assertIn("54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock", tell["to"])
        self.assertIn("idle since 12:00 PDT, nothing running; bumped", tell["text"])
        idle = stall_watch.saved_stretch(path)
        self.assertEqual(idle["since"], held["since"])
        self.assertTrue(idle["tell_sent"])
        self.assertTrue(idle["bump_sent"])
        self.assertEqual(self.tick(START + 602).returncode, 0)
        self.assertEqual(self.sent(), sent)

    def test_holding_turn_end_without_outside_party_bumps_idle_unit(self) -> None:
        self.configure({"showrunner": ["unit-one"]}, stall_minutes=10)
        self.panes["unit-one"]["pane"] = "— holding: waiting on a decision\n"
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 600).returncode, 0)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()},
                         {"bump", "tell"})

    def test_a_hold_that_states_its_end_is_not_reported_before_then(self) -> None:
        """START is 12:00 PDT: a hold ending at 14:00, dated or not, is reported only once 14:00 is past."""
        for status in ("— holding: waiting on the re-measure window, which ends 2026-10-06 14:00 PDT",
                       "— holding: waiting on the re-measure window until 14:00 PDT",
                       "— holding: waiting on the window until 21:00 UTC",
                       "— holding: waiting on the window, which opens Tue 10-06 14:00 PDT"):
            with self.subTest(status=status):
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.send_log.unlink(missing_ok=True)
                self.panes["unit-one"]["pane"] = status + "\n"
                for at in (START, START + 300, START + 7199):
                    self.assertEqual(self.tick(at).returncode, 0)
                self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 7199 + 300).returncode, 0)
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})

    def test_a_hold_naming_a_past_time_and_no_outside_party_bumps(self) -> None:
        """A time without a date is the nearest one: 11:50 read at 12:00 is this morning, not tonight."""
        for status in ("— holding: waiting on the tests since 11:50 PDT",
                       "— holding: waiting on the window, which ended 2026-10-06 11:00 PDT",
                       "— holding: waiting on the window, which closed Mon 10-05 14:00 PDT"):
            with self.subTest(status=status):
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.send_log.unlink(missing_ok=True)
                self.panes["unit-one"]["pane"] = status + "\n"
                self.assertEqual(self.tick(START).returncode, 0)
                self.assertEqual(self.tick(START + 300).returncode, 0)
                self.assertEqual(len(self.sent()), 2)
                self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
                self.assertIn("nothing running; bumped", next(item["text"] for item in self.sent() if item["key"].endswith(":tell")))

    def test_shell_seen_then_gone_starts_a_new_idle_stretch(self) -> None:
        _ = self.tick(START)
        _ = self.tick(START + 300)
        self.assertEqual(len(self.sent()), 2)
        worker = subprocess.Popen(["sleep", str(TEST_HANG_GUARD_SECS)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.children.append(worker)
        self.process_rows.append(f"{worker.pid} {self.unit_one_pid} bash running")
        _ = self.tick(START + 360)
        _ = self.process_rows.pop()
        _ = self.tick(START + 361)
        self.assertEqual(len(self.sent()), 2)
        _ = self.tick(START + 661)
        self.assertEqual(len(self.sent()), 4)

    def test_done_turn_end_is_never_stalled(self) -> None:
        self.panes["unit-one"]["pane"] = "— done: phase finished\n"
        _ = self.tick(START)
        _ = self.tick(START + 3600)
        self.assertEqual(self.sent(), [])

    def test_done_turn_ends_reported_stretch_before_same_holding_status_returns(self) -> None:
        self.panes["unit-one"]["pane"] = "— holding: waiting on the tests\n"
        _ = self.tick(START)
        _ = self.tick(START + 300)
        first_keys = {item["key"] for item in self.sent()}
        self.panes["unit-one"]["pane"] = "— done: phase finished\n"
        _ = self.tick(START + 360)
        self.panes["unit-one"]["pane"] = "— holding: waiting on the tests\n"
        _ = self.tick(START + 361)
        _ = self.tick(START + 661)
        second = self.sent()[2:]
        self.assertEqual(len(second), 2)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in second}, {"bump", "tell"})
        self.assertTrue(first_keys.isdisjoint({item["key"] for item in second}))

    def test_failed_showrunner_delivery_retries_without_rebumping_unit(self) -> None:
        _ = self.fail_file.write_text(json.dumps([f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}"]))
        _ = self.tick(START)
        _ = self.tick(START + 300)
        first = self.sent()
        self.assertEqual(len(first), 2)
        _ = self.tick(START + 360)
        retry = self.sent()[2:]
        self.assertEqual(len(retry), 1)
        self.assertTrue(retry[0]["key"].endswith(":tell"))
        self.assertEqual(retry[0]["key"], next(item["key"] for item in first if item["key"].endswith(":tell")))
        _ = self.fail_file.write_text("[]")
        _ = self.tick(START + 420)
        _ = self.tick(START + 480)
        self.assertEqual(len(self.sent()), 4)

    def test_running_shell_or_worker_launcher_prevents_a_bump(self) -> None:
        director = next(row for row in staff.find(kind="unit")
                        if row.current_session == unit_session("unit-one"))
        supervisors: dict[int, list[str] | detached_run_process.ProcessArgumentsUnavailable] = {}

        def process_args(pid: int) -> list[str] | detached_run_process.ProcessArgumentsUnavailable | detached_run_process.ProcessAbsent:
            return supervisors.get(pid, detached_run_process.ProcessAbsent())

        cases = (
            ("director run by name", "", herdr.AgentStatus.IDLE, "director name", False, "running"),
            ("director run by ID", "", herdr.AgentStatus.IDLE, "director ID", False, "running"),
            ("director name with another ID", "", herdr.AgentStatus.IDLE, "director other ID", False, "running"),
            ("director run through a symlink", "", herdr.AgentStatus.IDLE, "director symlink", False, "running"),
            ("unreadable supervisor arguments", "", herdr.AgentStatus.IDLE, "director unreadable", False, "running"),
            ("shell", "bash", herdr.AgentStatus.IDLE, "", False, "running"),
            ("launcher", "bash scripts/agents/agent_bg.sh", herdr.AgentStatus.IDLE, "", False, "running"),
            ("busy pane", "", herdr.AgentStatus.WORKING, "", False, "running"),
            ("idle pane", "", herdr.AgentStatus.IDLE, "", False, "idle bump requested"),
            ("live detached run", "", herdr.AgentStatus.IDLE, "running", False, "running"),
            ("finished detached run", "", herdr.AgentStatus.IDLE, "finished", False, "idle bump requested"),
            ("malformed record beside a live run", "", herdr.AgentStatus.IDLE, "malformed", False, "idle bump requested"),
            ("live detached run outside the run roots", "", herdr.AgentStatus.IDLE, "running", True, "running"),
        )
        for pid, (label, command, status, detached_status, outside_roots, decision) in enumerate(cases, start=900001):
            with (self.subTest(case=label), ExitStack() as cleanup,
                  mock.patch.object(detached_run_process, "process_args", side_effect=process_args)):
                supervisors.clear()
                director_run = detached_status.startswith("director ")
                pane_worker = None if director_run else fixture_member("worker", name="test", parent=director.id)
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.send_log.unlink(missing_ok=True)
                with mock.patch.object(worker_panes, "observe_parents", return_value={}):
                    initial = self.tick(START)
                self.assertEqual(initial.returncode, 0, initial.stderr)
                self.assertIn("inspected showrunner/unit-one: fresh", initial.stdout)
                held_folder = self.root / "held" / "unit-one"
                if detached_status == "director symlink":
                    real_folder = held_folder.rename(self.root / "held-real")
                    _ = cleanup.callback(real_folder.rename, held_folder)
                    held_folder.symlink_to(real_folder, target_is_directory=True)
                    _ = cleanup.callback(held_folder.unlink)
                if outside_roots:
                    outside_folder = self.root / "outside" / "unit-one"
                    outside_folder.parent.mkdir()
                    _ = held_folder.rename(outside_folder)
                    held_folder = outside_folder
                    self.unheld_runs.add("unit-one")
                    _ = staff.set_run(director.id, staff.OpenRun(held_folder))
                detached_folder = held_folder / "detached_runs"
                malformed = detached_folder / "zz-malformed.json"
                if detached_status:
                    detached_folder.mkdir(parents=True, exist_ok=True)
                    owner = pane_worker or director
                    run_id = "worker-test"
                    owner_id = staff.StaffId("") if detached_status == "director name" else owner.id
                    if detached_status == "director other ID":
                        owner_id = staff.StaffId(fixture_runtime_id("other detached owner"))
                        run_id = f"{run_id}@{owner_id}"
                    record: detached_run_record.RunRecord = {
                        "run_id": run_id, "status": "finished" if detached_status == "finished" else "running",
                        "session_dir": str(detached_folder.parent),
                        "worker": "old-director-name" if detached_status == "director ID" else owner.name,
                        "staff_id": owner_id,
                        "label": "worker tests", "command": ["test"],
                        "log": str(detached_folder / f"{run_id}.log"), "started_at": START,
                        "pid": pid, "director_dir": str(self.root), "done_message_file": "",
                    }
                    path = detached_folder / f"{run_id}.json"
                    _ = path.write_text(json.dumps(record))
                    if record["status"] == "running":
                        supervisors[pid] = (detached_run_process.ProcessArgumentsUnavailable()
                                            if detached_status == "director unreadable"
                                            else ["detached_runs.py", "supervise", str(path.resolve())])
                    if detached_status == "malformed":
                        _ = malformed.write_text("{")
                if command:
                    worker = subprocess.Popen(["sleep", str(TEST_HANG_GUARD_SECS)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    self.children.append(worker)
                    claude_pid = self.unit_one_pid
                    self.process_rows.append(f"{worker.pid} {claude_pid} {command} running")
                observed: dict[staff.StaffId, list[worker_panes.WorkerPane]] = {}
                if pane_worker is not None:
                    observed[director.id] = [worker_panes.OpenWorker(pane_worker, "w2:p1", "worker-terminal", status)]
                with mock.patch.object(worker_panes, "observe_parents", return_value=observed):
                    result = self.tick(START + 300)
                if detached_status == "malformed":
                    malformed.unlink()
                    self.assertIn(f"stall-watch: detached runs: {director.name}: {malformed}: worker state unreadable",
                                  result.stderr)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"inspected showrunner/unit-one: {decision}", result.stdout)
                if command:
                    _ = self.process_rows.pop()
                if decision == "running":
                    self.assertEqual(self.sent(), [])
                    saved = cast(stall_watch.Stretch, json.loads(self.watches["unit-one"].stretch_path.read_text()))
                    self.assertEqual(saved["since"], START + 300)
                    supervisors.clear()
                    with mock.patch.object(worker_panes, "observe_parents", return_value={}):
                        fresh = self.tick(START + 301)
                    self.assertEqual(fresh.returncode, 0, fresh.stderr)
                    self.assertIn("inspected showrunner/unit-one: fresh", fresh.stdout)
                    self.assertEqual(self.sent(), [])
                else:
                    sent = self.sent()
                    self.assertEqual(len(sent), 2)
                    self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in sent}, {"bump", "tell"})

    def test_work_the_unit_started_outside_its_tree_prevents_a_bump(self) -> None:
        """A build a unit backgrounded is reparented away from its Claude but keeps the unit's marks."""
        for unit, bumps in (("unit-one", 0), ("unit-two", 2)):
            with self.subTest(unit=unit):
                self.state.mkdir(exist_ok=True)
                for path in self.state.glob("*.json"):
                    path.unlink()
                self.send_log.unlink(missing_ok=True)
                _ = self.tick(START)
                marks = {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": unit_session(unit)}
                worker = subprocess.Popen(MARKED_SLEEPER, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                          env={**os.environ, **marks})
                self.children.append(worker)
                self.process_rows.append(f"{worker.pid} 1 sleep 60")
                _ = self.tick(START + 300)
                self.assertEqual(len(self.sent()), bumps)
                _ = self.process_rows.pop()

    def test_detached_work_with_a_native_session_prevents_a_bump(self) -> None:
        worker = subprocess.Popen(MARKED_SLEEPER, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  env={**self.environment, "CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": unit_session("unit-one")})
        self.children.append(worker)
        self.process_rows.append(f"{worker.pid} 1 sleep 60")
        for at in (START, START + 300):
            result = self.tick(at)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.sent(), [])
        _ = self.process_rows.pop()
        result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})

    def test_recent_transcript_or_subagent_activity_prevents_a_bump(self) -> None:
        _ = self.tick(START)
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        os.utime(transcript, (START + 100, START + 100))
        _ = self.tick(START + 300)
        self.assertEqual(self.sent(), [])
        os.utime(transcript, (START - 3600, START - 3600))
        subagent = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee" / "subagents" / "worker.jsonl"
        subagent.parent.mkdir(parents=True)
        _ = subagent.write_text("{}\n")
        os.utime(subagent, (START + 100, START + 100))
        _ = self.tick(START + 301)
        self.assertEqual(self.sent(), [])
        _ = self.tick(START + 401)
        self.assertEqual(len(self.sent()), 2)

    def test_transcript_activity_moves_unreported_idle_start_and_delivery_key(self) -> None:
        _ = self.tick(START)
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        os.utime(transcript, (START + 100, START + 100))
        _ = self.tick(START + 300)
        self.assertEqual(self.sent(), [])
        _ = self.tick(START + 399)
        self.assertEqual(self.sent(), [])
        _ = self.tick(START + 400)
        sent = self.sent()
        self.assertEqual(len(sent), 2)
        self.assertTrue(all(f":{START + 100}:" in item["key"] for item in sent))
        self.assertTrue(all("idle since 12:01 PDT" in item["text"] for item in sent))

    def test_transcript_reply_keeps_reported_stretch_and_failed_delivery_key(self) -> None:
        _ = self.fail_file.write_text(json.dumps([f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}"]))
        _ = self.tick(START)
        _ = self.tick(START + 300)
        first = self.sent()
        transcript = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        os.utime(transcript, (START + 350, START + 350))
        _ = self.tick(START + 360)
        retry = self.sent()[2:]
        self.assertEqual(len(retry), 1)
        self.assertEqual(retry[0]["key"], next(item["key"] for item in first if item["key"].endswith(":tell")))

    def test_defunct_worker_process_does_not_count_as_running_work(self) -> None:
        _ = self.tick(START)
        claude_pid = self.unit_one_pid
        self.process_rows.append(f"999999 {claude_pid} bash scripts/agents/agent_bg.sh <defunct>")
        _ = self.tick(START + 300)
        self.assertEqual(len(self.sent()), 2)

    def test_process_descendants_stop_at_a_repeated_pid(self) -> None:
        director = self.unit_one_pid
        worker = stall_watch.Process(director + 1, director, "bash running")
        for cycle in (
            stall_watch.Process(director, director, "claude"),
            stall_watch.Process(director, worker.pid, "claude"),
        ):
            with self.subTest(parent=cycle.parent):
                # Bound this in-memory scan even when a regression repeats the cycle.
                guard = LauncherHangGuard("stall-watch process scan", wall_monotonic() - TEST_HANG_GUARD_SECS + 2)
                with guard.protect():
                    self.assertEqual(stall_watch.descendants(director, [cycle, worker]), [worker])

    def test_subagent_activity_counts_without_a_parent_transcript(self) -> None:
        _ = self.tick(START)
        (self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl").unlink()
        subagent = self.projects / "project" / "204f532d-a97a-59e7-a6a7-caf86af3f5ee" / "subagents" / "worker.jsonl"
        subagent.parent.mkdir(parents=True)
        _ = subagent.write_text("{}\n")
        os.utime(subagent, (START + 100, START + 100))
        _ = self.tick(START + 300)
        self.assertEqual(self.sent(), [])

    def test_added_config_unit_is_watched_and_removed_unit_is_dropped(self) -> None:
        _ = self.tick(START)
        _ = self.unit("unit-two")
        self.configure({"showrunner": ["unit-one", "unit-two"]})
        _ = self.tick(START + 300)
        self.assertEqual(len(self.sent()), 2)
        _ = self.tick(START + 600)
        self.assertEqual(len(self.sent()), 4)
        self.assertEqual({item["key"] for item in self.sent()[2:]},
                         {f"stall-watch:{unit_session('unit-two')}:{START + 300}:bump",
                          f"stall-watch:{unit_session('unit-two')}:{START + 300}:tell"})
        self.configure({"showrunner": ["unit-one"]})
        self.panes["unit-two"]["pane"] = "— gate: changed\n"
        _ = self.tick(START + 901)
        _ = self.tick(START + 1201)
        self.assertEqual(len(self.sent()), 4)

    def test_standby_unit_is_skipped_until_its_mark_says_running(self) -> None:
        self.states["unit-one"] = "standing-by"
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 600).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.assertFalse(self.watches["unit-one"].stretch_path.exists())
        self.states["unit-one"] = "running"
        self.assertEqual(self.tick(START + 601).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.tick(START + 901).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()},
                         {"bump", "tell"})

    def test_finished_registry_unit_has_no_notice_or_stretch(self) -> None:
        self.configure_registered({"showrunner": [("unit-one", "run-finished")]})
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 600).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.assertFalse(self.watches["unit-one"].stretch_path.exists())

    def test_a_retired_unit_is_skipped(self) -> None:
        self.retired.add("unit-one")
        self.configure({"showrunner": ["unit-one"]})
        first = self.tick(START)
        second = self.tick(START + 600)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(self.sent(), [])
        self.assertFalse(self.watches["unit-one"].stretch_path.exists())

    def test_a_unit_named_review_unit_is_bumped(self) -> None:
        self.configure_registered({"showrunner": [("review", "running")]})
        _ = self.unit("review")

        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 600).returncode, 0)
        sent = self.sent()
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in sent}, {"bump", "tell"})
        self.assertTrue(all(item["key"].startswith(f"stall-watch:{unit_session('review')}:") for item in sent), sent)

    def test_finished_units_are_skipped_while_a_running_unit_is_bumped(self) -> None:
        self.configure_registered({"showrunner": [
            ("build-report", "run-finished"),
            ("hook", "running"),
            ("notifier", "run-finished"),
        ]})
        for name in ("build-report", "hook", "notifier"):
            _ = self.unit(name)

        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 600).returncode, 0)
        sent = self.sent()
        self.assertEqual(len(sent), 2)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in sent}, {"bump", "tell"})
        self.assertTrue(all(item["key"].startswith(f"stall-watch:{unit_session('hook')}:") for item in sent))
        for name in ("build-report", "notifier"):
            self.assertFalse(self.watches[name].stretch_path.exists())

    def test_a_marked_session_of_a_unit_the_doc_does_not_list_is_not_watched(self) -> None:
        _ = self.panes.pop("unit-one")
        _ = self.unit("unit-one-extra")
        _ = self.tick(START)
        _ = self.tick(START + 600)
        self.assertEqual(self.sent(), [])

    def test_configured_showrunner_without_live_session_is_not_watched(self) -> None:
        showrunner = self.sessions / f"{os.getpid()}.json"
        record = cast(dict[str, object], json.loads(showrunner.read_text()))
        record["running"] = False
        _ = showrunner.write_text(json.dumps(record))
        _ = self.tick(START)
        _ = self.tick(START + 600)
        self.assertEqual(self.sent(), [])

    def test_unreadable_session_records_are_reported_and_the_unit_is_skipped(self) -> None:
        # The unit's own record cannot be read, which says nothing about whether its Claude runs.
        _ = (self.sessions / f"{self.unit_one_pid}.json").write_text(
            json.dumps({"pid": "unreadable", "sessionId": "", "name": "", "running": False}))
        result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"stall-watch: unit-one: the session record of pid {self.unit_one_pid} could not be read", result.stderr)
        self.assertEqual(self.tick(START + 600).returncode, 0)
        self.assertEqual(self.sent(), [])

    def test_a_showrunner_lookup_that_cannot_say_sends_nothing(self) -> None:
        self.environment["STALL_TEST_SESSION_ERRORS"] = json.dumps(["session:54c9fdb8-6dfc-55dd-8242-a523c2e9f81f"])
        # The script's exception handler, outside main(), formats this failure.
        _ = self.tick(START, subprocess_cli=True)
        result = self.tick(START + 600, subprocess_cli=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot tell whether session:54c9fdb8-6dfc-55dd-8242-a523c2e9f81f is running", result.stderr)
        self.assertEqual(self.sent(), [])

    def test_a_renamed_showrunner_is_still_told_of_its_stalled_unit(self) -> None:
        _ = self.record_session(os.getpid(), "54c9fdb8-6dfc-55dd-8242-a523c2e9f81f", "renamed-since-it-registered")
        _ = self.tick(START)
        _ = self.tick(START + 600)
        self.assertEqual([one["to"] for one in self.sent() if "idle since" in one["text"] and "bumped" in one["text"]],
                         [f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}"])


if __name__ == "__main__":
    _ = unittest.main()

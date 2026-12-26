"""Stall watcher tests with isolated notifier, sessions, processes and relays."""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import fcntl
import hashlib
import io
from contextlib import ExitStack, redirect_stderr, suppress
import json
import os
import select
import socket
import subprocess
import sys
import time
import unittest
from unittest import mock
from datetime import datetime
from pathlib import Path
from uuid import uuid4
from typing import cast, final
from zoneinfo import ZoneInfo
from scripts.lib import unit_runs
from scripts.lib.process_supervisor import ManagedProcess, launch
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.production import showrunners, staff
from scripts.agents.remote import local_machine
from scripts.production.staff_test_support import (
    fixture_member, fixture_runtime_id, showrunner_relationship, unit_membership,
)
from scripts.herdr import pane_reader, herdr
from scripts.production import stall_watch
from scripts.production.session_pane import HerdrFailure, read_place, agent_status
from scripts.message import sessions
from scripts.production.test_showrunners import stalled_session_reader
from scripts.agents import pane_record
from scripts.production import session_staff, unit_lookup
from scripts.lib import conf_reads
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lint.memory_test_support import copy_config_file_fixture
from scripts.production.stall_watch_test_support import (
    EDIT_PROMPT, PANE, PROMPT_KEY, RETIRE, SCRIPT, START, StallWatchFixture, executable, host_prompt_key,
    tool_call, unit_session, setUpModule as setUpModule,
)


@final
class StallWatchTests(StallWatchFixture):
    def test_prompt_alert_seconds_reads_changed_config(self) -> None:
        path = self.root / "production.conf"
        self.environment["CONF_DIR"] = str(self.root)
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        _ = path.write_text("# range: 0..\nprompt_alert_seconds=120\n")
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 60).returncode, 0)
        self.assertEqual(self.sent(), [])
        _ = path.write_text("# range: 0..\nprompt_alert_seconds=30\n")
        self.assertEqual(self.tick(START + 61).returncode, 0)
        self.assertTrue(any(item.get("to") == "user" for item in self.sent()))

    def test_migration_retries_interrupted_move_and_preserves_cancellation(self) -> None:
        row = unit_membership("showrunner", "unit-one")
        self.state.mkdir()
        digest = hashlib.sha256(b"showrunner\0unit-one").hexdigest()
        stretch = self.state / f"{digest}.json"
        _ = stretch.write_text('{"since": 17}\n')
        generation_marks = {
            self.state / f"{row.id}.1.json": '{"since": 17}\n',
            self.state / f"{row.id}.2.json": '{"since": 42}\n',
        }
        for path, content in generation_marks.items():
            _ = path.write_text(content)
        source = self.state / f"{digest}.prompt.json"
        old_key = "stall-watch:prompt:showrunner:unit-one"
        prompt = stall_watch.PromptWait(session_id=unit_session("unit-one"), created=START,
            key=old_key, since=START - 90, alerted=True, tool="tool", retiring=False)
        stall_watch.save_prompt(source, prompt)
        replace = Path.replace

        def interrupt_prompt_move(path: Path, target: Path) -> Path:
            if path == source:
                raise OSError("interrupted")
            return replace(path, target)

        with (mock.patch.multiple(stall_watch, STATE_DIR=self.state),
              mock.patch.object(subprocess, "run") as send):
            with (mock.patch.object(Path, "replace", interrupt_prompt_move),
                  self.assertRaisesRegex(OSError, "interrupted")):
                _ = stall_watch.migrate_staff_ids()
            target = self.state / f"{row.id}.prompt.json"
            self.assertTrue(source.exists())
            self.assertEqual(stall_watch.saved_prompt(source), prompt)
            self.assertEqual(stall_watch.migrate_staff_ids(), 0)
            self.assertFalse(source.exists())
            self.assertEqual(stall_watch.saved_prompt(target), prompt)
            before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.state.iterdir()}
            self.assertEqual(stall_watch.migrate_staff_ids(), 0)
            send.assert_not_called()
            self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns)
                              for path in self.state.iterdir()}, before)
            self.assertEqual((self.state / f"{row.id}.json").read_text(), '{"since": 17}\n')
            self.assertEqual({path: path.read_text() for path in generation_marks}, generation_marks)
            watch = stall_watch.watched_staff_unit("showrunner", "unit-one", row)
            self.assertIsNotNone(stall_watch.end_prompt(watch))
            retire = stall_watch.end_prompt(watch)
            assert retire is not None
            self.assertIn(old_key, retire.command)

    def test_migration_preserves_a_current_unit_alert_under_its_old_key(self) -> None:
        row = unit_membership("showrunner", "unit-one")
        old_key = f"stall-watch:prompt:{row.id}"
        self.environment["USER_ZONE"] = "America/Los_Angeles"
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        with mock.patch.object(stall_watch, "prompt_key", return_value=old_key):
            for offset in (0, 60):
                result = self.tick(START + offset)
                self.assertEqual(result.returncode, 0, result.stderr)
        before = self.prompt_state().read_bytes()
        deliveries = self.sent()
        values = self.last_alert_values()
        self.assertEqual((values["request"], values["since"]), ("edit panes.py", "12:00 PDT"))
        with (mock.patch.object(stall_watch, "STATE_DIR", self.state),
              mock.patch.object(subprocess, "run") as send):
            self.assertEqual(stall_watch.migrate_staff_ids(), 0)
            send.assert_not_called()
        self.assertEqual(self.prompt_state().read_bytes(), before)
        self.assertEqual(self.sent(), deliveries)
        self.assertEqual(self.prompt_followups()[0]["key"], old_key)

    def test_migration_lists_an_unmatched_file(self) -> None:
        self.state.mkdir()
        orphan = self.state / "unknown.json"
        _ = orphan.write_text("{}\n")
        errors = io.StringIO()
        with mock.patch.object(stall_watch, "STATE_DIR", self.state), redirect_stderr(errors):
            self.assertEqual(stall_watch.migrate_staff_ids(), 1)
        self.assertIn(str(orphan), errors.getvalue())
        self.assertEqual(orphan.read_text(), "{}\n")

    def test_migration_recognizes_a_current_showrunner_prompt_file(self) -> None:
        row = self.showrunner_pane("builds")
        self.state.mkdir()
        path = self.state / f"{row.id}.prompt.json"
        stall_watch.save_prompt(path, stall_watch.PromptWait(
            session_id=row.current_session, created=START, key=host_prompt_key(row.id),
            since=START, alerted=True, tool="", retiring=False))
        before = path.read_bytes()
        errors = io.StringIO()
        with mock.patch.object(stall_watch, "STATE_DIR", self.state), redirect_stderr(errors):
            self.assertEqual(stall_watch.migrate_staff_ids(), 0)
        self.assertEqual(errors.getvalue(), "")
        self.assertEqual(path.read_bytes(), before)

    def test_store_keys_survive_a_rename_and_transfer(self) -> None:
        row = unit_membership("showrunner", "unit-one")
        parent = showrunner_relationship("receiver")
        with mock.patch.object(stall_watch, "STATE_DIR", self.state):
            watch = stall_watch.watched_staff_unit("showrunner", "unit-one", row)
            before = (watch.stretch_path, watch.prompt_path, PROMPT_KEY)
            _ = staff.rename(row.id, "renamed")
            moved = staff.move(row.id, staff.ReportsTo(parent.id))
            watch = stall_watch.watched_staff_unit("receiver", "renamed", moved)
            self.assertEqual((watch.stretch_path, watch.prompt_path, watch.prompt_key), before)

    def codex_unit(self, name: str, session: str) -> session_staff.LabeledProductions:
        """Put a Codex conversation in the pane of the fixture unit."""
        pane = session_staff.LabeledSession(
            name, session_staff.ClaudeNotRunning(), herdr.HerdrPlace("agents", f"w{self.panes['unit-one']['id']}:p1"),
            process=session_staff.ProvedCodexPaneProcess(self.unit_one_pid, "codex"),
            identity=session_staff.LiveSession(session))
        return session_staff.LabeledProductions({"showrunner": {name: pane}})

    def test_live_codex_unit_gets_the_stall_check(self) -> None:
        parent = showrunner_relationship("showrunner")
        socket_address = f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}"
        codex_address = f"codex:{parent.current_session}"
        codex_showrunner = showrunners.ShowrunnerDiscovery([showrunners.Showrunner(
            session="", socket="", address=codex_address, name="showrunner", zone="America/Los_Angeles", doc="")])
        observed = self.codex_unit("unit-one", unit_session("unit-one"))
        for showrunner_address in (socket_address, codex_address):
            with (self.subTest(showrunner=showrunner_address), ExitStack() as patches):
                self.send_log.unlink(missing_ok=True)
                self.watches["unit-one"].stretch_path.unlink(missing_ok=True)
                _ = patches.enter_context(mock.patch.object(session_staff, "group_labeled_sessions", return_value=observed))
                if showrunner_address == codex_address:
                    _ = patches.enter_context(mock.patch.object(
                        showrunners, "registered_showrunners", return_value=codex_showrunner))
                for at in (START, START + 299):
                    result = self.tick(at)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.sent(), [])
                self.assertEqual(self.tick(START + 300).returncode, 0)
                self.assertCountEqual([item["to"] for item in self.sent()],
                                      [f"codex:{unit_session('unit-one')}", showrunner_address])

    def test_codex_pane_without_a_staff_row_is_skipped(self) -> None:
        observed = self.codex_unit("i1716-unlisted", unit_session("unlisted"))
        with (mock.patch.object(session_staff, "group_labeled_sessions", return_value=observed),
              mock.patch.object(unit_lookup, "unit_row", wraps=unit_lookup.unit_row) as lookup):
            result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        lookup.assert_not_called()
        self.assertEqual(self.sent(), [])

    def test_showrunner_alert_route_uses_the_stored_kind(self) -> None:
        live = replace(showrunner_relationship("route-live"), name="i1716-route-live")
        test = replace(live, id=staff.StaffId(str(uuid4())), current_session=staff.StaffId(str(uuid4())),
                       kind="test_showrunner", name="fixture-test-route",
                       ownership=staff.RecordedOwnership(1, "codex", local_machine()))
        record = staff.StaffSnapshot((live, test))
        for name, expected in ((live.name, "/fixture.sock"), (test.name, f"staff:{test.id}"),
                               ("i1716-missing", "/fixture.sock")):
            with self.subTest(name=name):
                configured = showrunners.Showrunner(session="", name=name, socket="/fixture.sock", zone="UTC", doc="")
                route = stall_watch._showrunner_route(configured, record)  # pyright: ignore[reportPrivateUsage]
                self.assertEqual(route, expected)

    def test_a_new_owner_starts_an_idle_stretch_without_the_old_owner_marks(self) -> None:
        _ = copy_config_file_fixture(SCRIPT.parents[2] / "config/machines.conf", self.root / "machines.conf")
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        parent = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        row = fixture_member("test_unit", name=f"{prefix}-unit", parent=parent.id)
        before = datetime.fromtimestamp(START, ZoneInfo("UTC"))
        row = staff.publish_owner(row, row.current_session, "claude", local_machine(), started_at=before)
        self.state.mkdir(exist_ok=True)
        with mock.patch.object(stall_watch, "STATE_DIR", self.state):
            watch = stall_watch.watched_staff_unit(parent.name, row.name, row)
            stall_watch.save_stretch(watch.stretch_path, stall_watch.Stretch(
                pane_hash="unchanged", since=START, bump_sent=True, tell_sent=True, reported_status="idle"))
            successor = staff.publish_owner(row, staff.native_id(fixture_runtime_id(f"{prefix}-successor")),
                                            "codex", local_machine(), started_at=before)
            next_watch = stall_watch.watched_staff_unit(parent.name, row.name, successor)
            stretch = stall_watch.read_stretch(next_watch.stretch_path, "unchanged", START + 30, 1800)
            stall_watch.save_stretch(next_watch.stretch_path, stretch)
            self.assertFalse(watch.stretch_path.exists())
        self.assertEqual(stretch["since"], START + 30)
        self.assertFalse(stretch["bump_sent"])
        self.assertFalse(stretch["tell_sent"])

    def test_save_stretch_continues_after_an_old_generation_file_cannot_be_removed(self) -> None:
        blocked = self.root / "owner.1.json"
        obsolete = self.root / "owner.2.json"
        current = self.root / "owner.3.json"
        blocked.touch()
        obsolete.touch()
        stretch = stall_watch.Stretch(pane_hash="idle", since=START, bump_sent=False, tell_sent=False, reported_status="")
        unlink = Path.unlink

        def remove(path: Path, *, missing_ok: bool = False) -> None:
            if path == blocked:
                raise PermissionError("fixture cannot remove the file")
            unlink(path, missing_ok=missing_ok)

        errors = io.StringIO()
        with (mock.patch.object(Path, "glob", return_value=iter((blocked, obsolete))),
              mock.patch.object(Path, "unlink", autospec=True, side_effect=remove), redirect_stderr(errors)):
            stall_watch.save_stretch(current, stretch)
        self.assertEqual(json.loads(current.read_text()), stretch)
        self.assertTrue(blocked.exists())
        self.assertFalse(obsolete.exists())
        self.assertIn(str(blocked), errors.getvalue())
        self.assertIn("fixture cannot remove the file", errors.getvalue())

    def moved_director_run(self, *, finished: bool = False) -> Path:
        """Keep stale staff and document paths while the held run uses another worktree."""
        self.states["unit-one"] = "run-finished"
        worktree = self.root / "current-worktree"
        row = next(row for row in staff.find(kind="unit") if row.current_session == unit_session("unit-one"))
        self.run_records["active-run"] = [
            {"event_type": "run_started", "run_started_at": 2.0, "working_dir": str(worktree),
             "main_agent": {"session_id": row.current_session}},
            *([{"event_type": "run_finished"}] if finished else []),
        ]
        return worktree

    def test_staff_director_in_another_worktree_is_bumped_once_per_stretch(self) -> None:
        current = self.moved_director_run()
        doc = self.root / "showrunner-production.md"
        self.assertNotIn(str(current), doc.read_text())
        row = next(row for row in staff.find(kind="unit") if row.current_session == unit_session("unit-one"))
        self.assertNotEqual(row.worktree, staff.PresentWorktree(local_machine(), current))
        self.assertEqual(self.tick(START).returncode, 0)
        result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})
        self.assertTrue(any("idle since" in item["text"] and "nothing running; bumped" in item["text"]
                            for item in self.sent()))
        self.assertIn("inspected showrunner/unit-one: idle bump requested", result.stdout)
        saved = {path: path.read_bytes() for path in self.state.glob("*.json")}
        again = self.tick(START + 660)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual({path: path.read_bytes() for path in self.state.glob("*.json")}, saved)

    def test_only_the_idle_unit_in_shared_folder_names_gets_a_bump(self) -> None:
        pid, _ = self.unit("unit-two")
        self.configure({"showrunner": ["unit-one", "unit-two"]})
        self.process_rows.append(f"900001 {pid} bash compile")
        _ = self.tick(START)
        for name in ("unit-one", "unit-two"):
            row = staff.local_snapshot().by_current_session(unit_session(name))
            assert row is not None
            folder = self.root / "held" / name / "unit"
            folder.mkdir()
            _ = (folder / unit_runs.STATE_FILE).write_text(json.dumps({"owner_staff_id": row.id, "run_id": name}))
            _ = staff.set_run(row.id, staff.OpenRun(folder))
        result = self.run_tick(START + 300, real_ps=False, subprocess_cli=False)
        self.assertIn("inspected showrunner/unit-two: running", result.stdout)
        self.assertCountEqual([item["key"] for item in self.sent()],
                              [f"stall-watch:{unit_session('unit-one')}:{START}:{kind}" for kind in ("bump", "tell")])

    def test_idle_time_restarts_after_a_gap_in_observation(self) -> None:
        _ = self.tick(START)
        os.utime(self.watches["unit-one"].stretch_path, (START, START))
        _ = self.watch_settings(**{"idle.restart_age_seconds": "1800"})
        now = START + 2400
        _ = self.tick(now)
        self.assertEqual(self.sent(), [])
        _ = self.tick(now + 300)
        self.assertIn(f"stall-watch:{unit_session('unit-one')}:{now}:bump", [item["key"] for item in self.sent()])

    def test_invalid_idle_setting_preserves_idle_state(self) -> None:
        _ = self.tick(START)
        path = self.watches["unit-one"].stretch_path
        saved = path.read_bytes()
        _ = self.watch_settings(**{"idle.bumps_per_pass": "0"})
        result = self.tick(START + 300)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("stall-watch: invalid idle settings", result.stderr)
        self.assertEqual(self.sent(), [])
        self.assertEqual(path.read_bytes(), saved)

    def test_seven_idle_units_receive_bumps_over_two_passes(self) -> None:
        names = ["unit-one", *(f"unit-{i}" for i in range(2, 8))]
        for name in names[1:]:
            _ = self.unit(name)
        self.configure({"showrunner": names})
        _ = self.tick(START)
        _ = self.watch_settings(**{"idle.bumps_per_pass": "4"})
        _ = self.tick(START + 300)
        self.assertCountEqual([item["key"].rsplit(":", 1)[-1] for item in self.sent()], ["bump", "tell"] * 4)
        _ = self.tick(START + 360)
        self.assertCountEqual([item["key"] for item in self.sent()],
                              [f"stall-watch:{unit_session(name)}:{START}:{kind}" for name in names for kind in ("bump", "tell")])

    def test_running_work_of_the_staff_director_resets_the_stretch(self) -> None:
        _ = self.moved_director_run()
        pid = int(self.panes["unit-one"]["pid"])
        self.assertEqual(self.tick(START).returncode, 0)
        self.process_rows.append(f"900001 {pid} bash compile-in-current-worktree")
        result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.sent(), [])
        self.assertIn("inspected showrunner/unit-one: running", result.stdout)
        saved = cast(dict[str, object], json.loads(
            self.watches["unit-one"].stretch_path.read_text()))
        self.assertEqual(saved["since"], START + 600)
        _ = self.process_rows.pop()
        self.assertEqual(self.tick(START + 601).returncode, 0)
        self.assertEqual(self.sent(), [])

    def test_finished_staff_director_run_is_not_eligible(self) -> None:
        _ = self.moved_director_run(finished=True)
        self.assertEqual(self.tick(START).returncode, 0)
        result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("inspected showrunner/unit-one:", result.stdout)
        self.assertEqual(self.sent(), [])
        self.assertFalse(self.watches["unit-one"].stretch_path.exists())

    def test_replacement_director_uses_the_recorded_director_of_the_held_run(self) -> None:
        _ = self.moved_director_run()
        old_session = unit_session("unit-old")
        self.run_records["active-run"][0]["main_agent"] = {"session_id": old_session}
        self.director_overrides["active-run"] = unit_session("unit-one")
        _ = self.unit("unit-old")
        self.states["unit-old"] = "standing-by"
        self.configure({"showrunner": ["unit-one", "unit-old"]})
        self.assertEqual(self.tick(START).returncode, 0)
        result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("inspected showrunner/unit-one: idle bump requested", result.stdout)
        self.assertNotIn("inspected showrunner/unit-old:", result.stdout)
        self.assertEqual(len(self.sent()), 2)

    def test_staff_director_without_a_held_run_is_not_eligible(self) -> None:
        self.unheld_runs.add("unit-one")
        self.assertEqual(self.tick(START).returncode, 0)
        result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("inspected showrunner/unit-one:", result.stdout)
        self.assertEqual(self.sent(), [])

    def test_staff_run_selection_uses_history_filenames(self) -> None:
        director = unit_session("unit-one")
        for alternate, selected in (("active-run", "unit-one"), ("unit-one-active", "unit-one")):
            with self.subTest(alternate=alternate):
                self.run_records = {alternate: [{
                    "event_type": "run_started", "run_started_at": 2.0, "working_dir": str(self.root),
                    "main_agent": {"session_id": director},
                }]}
                self.write_run_records()
                owner = staff.local_snapshot().by_current_session(director)
                assert owner is not None
                self.assertEqual(owner.run, staff.OpenRun(self.root / "held" / selected))

    def test_damaged_held_history_preserves_only_its_units_state(self) -> None:
        _ = self.unit("unit-two")
        self.configure({"showrunner": ["unit-one", "unit-two"]})
        self.assertEqual(self.tick(START).returncode, 0)
        path = self.watches["unit-one"].stretch_path
        saved = path.read_bytes()
        lookup = unit_lookup.HeldRunLookup.unfinished_held_run
        damaged = self.root / "history/runs/unit-one.jsonl"

        def damage(runs: unit_lookup.HeldRunLookup, session: str) -> unit_lookup.HeldRun | unit_lookup.HeldRunUnknown | unit_lookup.NoUnfinishedRun:
            if session == unit_session("unit-one"):
                _ = damaged.write_bytes(b"\xff\n")
            return lookup(runs, session)

        with mock.patch.object(unit_lookup.HeldRunLookup, "unfinished_held_run", damage):
            result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(path.read_bytes(), saved)
        lines = [line for line in result.stdout.splitlines() if "unit-one" in line]
        self.assertEqual(len(lines), 1)
        self.assertIn(str(damaged), lines[0])
        self.assertIn("run unknown", lines[0])
        self.assertIn("inspected showrunner/unit-two: idle bump requested", result.stdout)
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual({item["key"] for item in self.sent()},
                         {f"stall-watch:{unit_session('unit-two')}:{START}:bump",
                          f"stall-watch:{unit_session('unit-two')}:{START}:tell"})

    def test_inspection_deadline_prevents_later_history_reads_and_state_changes(self) -> None:
        _ = self.unit("unit-two")
        self.configure({"showrunner": ["unit-one", "unit-two"]})
        self.assertEqual(self.tick(START).returncode, 0)
        saved = {path: path.read_bytes() for path in self.state.glob("*.json")}
        (self.state / "inspection.cursor").unlink(missing_ok=True)
        clock = [0.0]
        original = unit_lookup.HeldRunLookup.unfinished_held_run
        sessions: list[str] = []

        def lookup(runs: unit_lookup.HeldRunLookup, session: str) -> unit_lookup.HeldRun | unit_lookup.HeldRunUnknown | unit_lookup.NoUnfinishedRun:
            sessions.append(session)
            found = original(runs, session)
            clock[0] = 100.0
            return found

        with (mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
              mock.patch.object(showrunners, "monotonic", side_effect=lambda: clock[0]),
              mock.patch.object(unit_lookup.HeldRunLookup, "unfinished_held_run", lookup),
              mock.patch.object(unit_runs, "held_by_session", wraps=unit_runs.held_by_session) as scan,
              mock.patch.object(stall_watch, "read_place") as panes):
            result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        scan.assert_not_called()
        self.assertEqual(sessions, [unit_session("unit-one")])
        panes.assert_not_called()
        self.assertEqual({path: path.read_bytes() for path in saved}, saved)
        self.assertEqual(self.sent(), [])

    def test_staff_unit_without_a_document_row_is_still_inspected(self) -> None:
        doc = self.root / "showrunner-production.md"
        _ = doc.write_text("\n".join(line for line in doc.read_text().splitlines() if "| unit-one |" not in line))
        self.assertEqual(self.tick(START).returncode, 0)
        result = self.tick(START + 600)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("inspected showrunner/unit-one: idle bump requested", result.stdout)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in self.sent()}, {"bump", "tell"})

    def test_a_stalled_discovery_keeps_prompt_work_and_returns_by_the_pass_deadline(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        saved = self.prompt_state().read_text()
        reader = stalled_session_reader(self.root)
        errors = io.StringIO()
        began = time.monotonic()
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(stall_watch, "STATE_DIR", self.state),
              mock.patch.object(stall_watch, "processes", return_value=[]),
              mock.patch.multiple(showrunners, SESSIONS=reader, NOTIFIER_STATE_DIR=self.notifier),
              mock.patch.object(unit_lookup, "read_run_states", return_value=unit_lookup.RunStates({})),
              redirect_stderr(errors)):
            _ = stall_watch.tick(START + 60, deadline=began + 0.15)
        self.assertLess(time.monotonic() - began, 1.5)
        self.assertEqual(errors.getvalue().count("showrunners: skipping showrunner-showrunner:"), 1)
        self.assertEqual(self.prompt_state().read_text(), saved)
        self.assertEqual(self.sent(), [])

    def test_failed_production_discovery_still_alerts_the_healthy_production(self) -> None:
        self.assertEqual(self.tick(START).returncode, 0)
        self.configure({"aaa-stalled": [], "showrunner": ["unit-one"]})
        stalled = showrunner_relationship("aaa-stalled")
        original = showrunners.socket_for

        def lookup(target: str, *, deadline: float) -> str | None:
            if target == f"session:{stalled.current_session}":
                raise TimeoutError("fixture lookup timed out; retained")
            return original(target, deadline=deadline)

        with mock.patch.object(showrunners, "socket_for", side_effect=lookup):
            result = self.tick(START + 300)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr.count("fixture lookup timed out; retained"), 1)
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual({item["to"] for item in self.sent()},
                         {f"uds:{self.root / '204f532d-a97a-59e7-a6a7-caf86af3f5ee.sock'}", f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}"})

    def test_slow_discovery_and_inspection_keep_skipped_state_for_the_next_pass(self) -> None:
        _ = self.unit("unit-two")
        self.configure({"showrunner": ["unit-one", "unit-two"]})
        for pane in self.panes.values():
            pane.update(pane=EDIT_PROMPT, agent_status="blocked")
        self.assertEqual(self.tick(START).returncode, 0)
        saved = {path: path.read_bytes() for path in self.state.glob("*.json")}
        original = showrunners.registered_showrunners
        for stage in ("text", "status"):
            (self.state / "inspection.cursor").unlink(missing_ok=True)
            clock = [0.0]

            def discover(*, deadline: float, membership: staff.StaffSnapshot) -> showrunners.ShowrunnerDiscovery:
                found = original(deadline=deadline, membership=membership)
                clock[0] = 98.0
                return found

            def inspect(place: unit_lookup.Place, *arguments: object, **keywords: object) -> str:
                self.assertEqual(place.pane, "w1:p1")
                self.assertTrue(arguments)
                self.assertEqual(keywords["deadline"], 100.0)
                if stage == "text":
                    clock[0] = 100.0
                    raise HerdrFailure("fixture pane deadline exhausted")
                return EDIT_PROMPT

            def status(place: unit_lookup.Place, *, deadline: float) -> str:
                self.assertEqual(place.pane, "w1:p1")
                self.assertEqual(deadline - clock[0], 2.0)
                clock[0] = deadline
                raise HerdrFailure("fixture status deadline exhausted")

            with (self.subTest(stage=stage),
                  mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
                  mock.patch.object(showrunners, "monotonic", side_effect=lambda: clock[0]),
                  mock.patch.object(showrunners, "registered_showrunners", side_effect=discover),
                  mock.patch.object(stall_watch, "read_place", side_effect=inspect) as reads,
                  mock.patch.object(stall_watch, "agent_status", side_effect=status) as statuses):
                result = self.tick(START + 60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertLessEqual(clock[0], 110.0)
                self.assertEqual(reads.call_count, 1)
                self.assertEqual(statuses.call_count, int(stage == "status"))
                self.assertEqual(result.stderr.count("stall-watch: unit-one:"), 1)
                self.assertEqual(result.stderr.count("stall-watch: unit-two:"), 1)
                self.assertEqual({path: path.read_bytes() for path in self.state.glob("*.json")}, saved)
                self.assertEqual(self.sent(), [])
        with (mock.patch.object(stall_watch, "read_place", wraps=read_place) as reads,
              mock.patch.object(stall_watch, "agent_status", wraps=agent_status) as statuses):
            result = self.tick(START + 61)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(reads.call_count, 2)
        self.assertEqual(statuses.call_count, 2)
        self.assertEqual(len(self.prompt_notices()), 2)
        self.assertEqual(len(self.prompt_followups()), 2)

    def test_exhausted_first_attempt_rotates_without_changing_alert_state(self) -> None:
        _ = self.unit("unit-two")
        self.configure({"showrunner": ["unit-one", "unit-two"]})
        self.assertEqual(self.tick(START).returncode, 0)
        saved = {path: path.read_bytes() for path in self.state.glob("*.json")}
        original = showrunners.registered_showrunners
        for stage in ("text", "status", "text-failure", "status-failure"):
            with self.subTest(stage=stage):
                for path, content in saved.items():
                    _ = path.write_bytes(content)
                _ = self.send_log.write_text("")
                (self.state / "inspection.cursor").unlink(missing_ok=True)
                clock = [0.0]
                reads: list[str] = []

                def discover(*, deadline: float, membership: staff.StaffSnapshot) -> showrunners.ShowrunnerDiscovery:
                    found = original(deadline=deadline, membership=membership)
                    clock[0] = 98.0
                    return found

                def inspect(place: unit_lookup.Place, *arguments: object, **keywords: object) -> str:
                    del arguments
                    reads.append(place.pane)
                    if place.pane == "w1:p1" and stage.startswith("text"):
                        clock[0] = cast(float, keywords["deadline"])
                        if stage.endswith("failure"):
                            raise HerdrFailure("fixture text deadline exhausted")
                    return PANE

                def status(place: unit_lookup.Place, *, deadline: float) -> str:
                    if place.pane == "w1:p1" and stage.startswith("status"):
                        clock[0] = deadline
                        if stage.endswith("failure"):
                            raise HerdrFailure("fixture status deadline exhausted")
                    return "idle"

                for pass_number in range(2):
                    clock[0] = 0.0
                    reads.clear()
                    with (mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
                          mock.patch.object(showrunners, "monotonic", side_effect=lambda: clock[0]),
                          mock.patch.object(showrunners, "registered_showrunners", side_effect=discover),
                          mock.patch.object(stall_watch, "read_place", side_effect=inspect),
                          mock.patch.object(stall_watch, "agent_status", side_effect=status)):
                        result = self.tick(START + 300 + pass_number)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertLessEqual(clock[0], 100.0)
                    slow = self.state / (unit_session("unit-one") + ".json")
                    self.assertEqual(slow.read_bytes(), saved[slow])
                    if pass_number == 0:
                        self.assertEqual(reads, ["w1:p1"])
                        self.assertEqual({path: path.read_bytes() for path in saved}, saved)
                        self.assertEqual(self.sent(), [])
                    else:
                        self.assertEqual(reads[0], "w2:p1")
                        self.assertEqual(len(self.sent()), 2, "a found alert must use this pass's reserve")
                        self.assertIn(f"uds:{self.root / '3764fee6-1374-598d-bb7d-1511c0d8b8e9.sock'}", {item["to"] for item in self.sent()})

    def test_persistently_slow_leading_panes_cannot_starve_later_alerts(self) -> None:
        names = ["unit-one", *(f"unit-{number}" for number in range(2, 14))]
        for name in names[1:]:
            _ = self.unit(name)
        _ = self.watch_settings(**{"idle.bumps_per_pass": str(len(names))})
        self.configure({"showrunner": names})
        self.assertEqual(self.tick(START).returncode, 0)
        clock = [0.0]
        inspected: list[str] = []
        ordered_panes = [f"w{names.index(name) + 1}:p1" for name in sorted(names)]
        previous_first = ordered_panes[0]

        def slow(place: unit_lookup.Place, *arguments: object, **keywords: object) -> str:
            del arguments, keywords
            inspected.append(place.pane)
            clock[0] += 10.0
            return PANE

        for pass_number in range(len(names)):
            clock[0] = 0.0
            inspected.clear()
            with (mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
                  mock.patch.object(showrunners, "monotonic", side_effect=lambda: clock[0]),
                  mock.patch.object(stall_watch, "read_place", side_effect=slow),
                  mock.patch.object(stall_watch, "agent_status", return_value="idle")):
                result = self.tick(START + 300 + pass_number)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertLessEqual(clock[0], 100.0)
            if pass_number == 0:
                self.assertEqual(len(self.sent()), 18, "alerts found in this pass must use its reserve")
            expected = ordered_panes[(ordered_panes.index(previous_first) + 1) % len(names)]
            self.assertEqual(inspected[0], expected, "the last pass's first attempt yields to its successor")
            previous_first = inspected[0]
        self.assertEqual(len(self.sent()), len(names) * 2)
        self.assertEqual({item["to"] for item in self.sent() if item["to"] != f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}"},
                         {f"uds:{self.root / (unit_session(name) + '.sock')}" for name in names})

    def test_failed_leading_reads_do_not_starve_a_healthy_pane(self) -> None:
        names = ["unit-one", *(f"unit-{number}" for number in range(2, 14))]
        for name in names[1:]:
            _ = self.unit(name)
        self.configure({"showrunner": names})
        self.assertEqual(self.tick(START).returncode, 0)
        clock = [0.0]

        def inspect(place: unit_lookup.Place, *arguments: object, **keywords: object) -> str:
            del arguments, keywords
            clock[0] += 10.0
            if place.pane != "w13:p1":
                raise HerdrFailure("fixture reader unavailable")
            return PANE

        for pass_number in range(len(names)):
            clock[0] = 0.0
            with (mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
                  mock.patch.object(showrunners, "monotonic", side_effect=lambda: clock[0]),
                  mock.patch.object(stall_watch, "read_place", side_effect=inspect),
                  mock.patch.object(stall_watch, "agent_status", return_value="idle")):
                self.assertEqual(self.tick(START + 300 + pass_number).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.assertIn(f"uds:{self.root / 'fdf3198c-88d1-5942-8de0-ccb90fa5c7b6.sock'}", {item["to"] for item in self.sent()})

    def test_a_herdr_unit_is_watched_through_a_joined_400_line_read(self) -> None:
        self.panes["unit-one"].update(session="native", label="native")
        first = self.tick(START, subprocess_cli=True)
        second = self.tick(START + 300, subprocess_cli=True)
        self.assertEqual((first.returncode, second.returncode), (0, 0), first.stderr + second.stderr)
        self.assertEqual(len(self.sent()), 2)
        calls = (self.root / "herdr.log").read_text().splitlines()
        self.assertIn(json.dumps(["--session", "native", "pane", "read", "w1:p1", "--source",
                                  "recent-unwrapped", "--lines", "400"]), calls)

    def test_reported_unit_is_not_bumped_again_after_its_session_is_renamed(self) -> None:
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 300).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        # A rename changes the herdr label and the Claude name. The mark, and so the unit, stays.
        self.panes["unit-one"].update(session="renamed-by-the-user", label="renamed-by-the-user")
        record_path = self.sessions / f"{self.unit_one_pid}.json"
        record = cast(dict[str, object], json.loads(record_path.read_text()))
        _ = record_path.write_text(json.dumps({**record, "name": "renamed-by-the-user"}))
        self.assertEqual(self.tick(START + 301).returncode, 0)
        self.assertEqual(len(self.sent()), 2)

    def test_stalled_unit_waits_at_gate_then_bumps_after_own_holding_returns(self) -> None:
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.tick(START + 300).returncode, 0)
        first = self.sent()
        self.assertEqual(len(first), 2)
        self.assertEqual({item["from"] for item in first}, {"stall-watch"})
        bump = next(item for item in first if item["key"].endswith(":bump"))
        tell = next(item for item in first if item["key"].endswith(":tell"))
        self.assertEqual(bump["to"], f"uds:{self.root / '204f532d-a97a-59e7-a6a7-caf86af3f5ee.sock'}")
        self.assertEqual(tell["to"], f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}")
        self.assertIn("idle since 12:00 PDT", bump["text"])
        self.assertIn("Continue your run", bump["text"])
        self.assertIn("Last status: none on screen", tell["text"])
        self.assertEqual(self.tick(START + 360).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.panes["unit-one"]["pane"] = "reply text\n" + PANE
        self.assertEqual(self.tick(START + 361).returncode, 0)
        self.assertEqual(self.tick(START + 661).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.panes["unit-one"]["pane"] = "— gate: ready for next step\n"
        self.assertEqual(self.tick(START + 662).returncode, 0)
        self.assertEqual(self.tick(START + 962).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.panes["unit-one"]["pane"] += "— holding: ready for next task\n"
        self.assertEqual(self.tick(START + 963).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.assertEqual(self.tick(START + 1263).returncode, 0)
        second = self.sent()[2:]
        self.assertEqual(len(second), 2)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in second}, {"bump", "tell"})
        self.assertIn("nothing running; bumped", next(item["text"] for item in second if item["key"].endswith(":tell")))
        self.assertNotEqual({item["key"] for item in first}, {item["key"] for item in second})

    def test_stalled_unit_bumps_again_when_its_status_names_only_own_work(self) -> None:
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.tick(START + 300).returncode, 0)
        first = self.sent()
        self.assertEqual(len(first), 2)
        self.assertEqual(self.tick(START + 360).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.panes["unit-one"]["pane"] = "reply text\n" + PANE
        self.assertEqual(self.tick(START + 361).returncode, 0)
        self.assertEqual(self.tick(START + 661).returncode, 0)
        self.assertEqual(len(self.sent()), 2)
        self.panes["unit-one"]["pane"] = "— holding: ready for next step\n"
        self.assertEqual(self.tick(START + 662).returncode, 0)
        self.assertEqual(self.tick(START + 962).returncode, 0)
        second = self.sent()[2:]
        self.assertEqual(len(second), 2)
        self.assertEqual({item["key"].rsplit(":", 1)[-1] for item in second}, {"bump", "tell"})
        self.assertIn("nothing running; bumped", next(item["text"] for item in second if item["key"].endswith(":tell")))
        self.assertNotEqual({item["key"] for item in first}, {item["key"] for item in second})

    def test_a_unit_at_a_permission_prompt_alerts_the_user_once_and_is_not_bumped(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.sent(), [])
        # A failed alert is sent again on the next tick.
        _ = self.fail_file.write_text('["user"]')
        failed = self.tick(START + 60)
        self.assertIn("alert", failed.stderr)
        _ = self.fail_file.write_text("[]")
        self.assertEqual(self.tick(START + 120).returncode, 0)
        self.assertEqual(self.tick(START + 900).returncode, 0)
        alerts = self.prompt_followups()
        self.assertEqual(len(alerts), 2, alerts)
        self.assertEqual(alerts[-1]["to"], "user")
        self.assertEqual(alerts[-1]["text-id"], "stall_watch.permission_prompt")
        self.assertEqual(alerts[-1]["need"], "blocked")
        values = self.last_alert_values()
        self.assertEqual((values["unit"], values["request"], values["since"]), ("unit-one", "edit panes.py", "12:00 PDT"))
        # The alert has the unit's key, which a retire cancels it by.
        self.assertEqual(alerts[-1]["key"], PROMPT_KEY)
        # No bump while it waits; its owner has received exactly one notice.
        self.assertEqual(len(self.prompt_notices()), 1)
        self.assertNotIn("uds:", " ".join(item["to"] for item in alerts))
        # The prompt is answered: the alert is retired, the idle clock starts again, and a new prompt alerts again.
        self.panes["unit-one"]["agent_status"] = "idle"
        self.panes["unit-one"]["pane"] = "— holding: ready for next step\n"
        self.assertEqual(self.tick(START + 960).returncode, 0)
        self.assertEqual(self.prompt_followups()[2:], [RETIRE])
        self.assertFalse(self.prompt_state().exists())
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.assertEqual(self.tick(START + 1000).returncode, 0)
        self.tell_prompt_owner(START + 1060)
        self.assertEqual(self.tick(START + 1060).returncode, 0)
        self.assertEqual([(item["to"], item["key"], item.get("command")) for item in self.prompt_followups()[3:]],
                         [("user", PROMPT_KEY, None)])
        self.assertEqual(len(self.prompt_notices()), 2)

    def test_a_prompt_tells_its_owner_once_then_alerts_only_after_the_configured_grace(self) -> None:
        _ = self.watch_settings(prompt_grace_seconds="120")
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        self.assertEqual(self.tick(START).returncode, 0)
        self.assertEqual(self.tick(START + 59).returncode, 0)
        self.assertEqual(self.sent(), [])
        self.tell_prompt_owner(START + 60)
        self.assertIn("edit panes.py", self.prompt_notices()[0]["text"])
        prompt = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        told = prompt.get("told", 0)
        self.assertEqual(told, START + 60)
        self.assertFalse(prompt["alerted"])
        self.assertEqual(self.tick(told + 119).returncode, 0)
        self.assertEqual(self.prompt_followups(), [])
        self.assertEqual(self.tick(told + 120).returncode, 0)
        self.assertEqual([item["to"] for item in self.prompt_followups()], ["user"])
        self.assertEqual(self.tick(START + 900).returncode, 0)
        self.assertEqual(len(self.prompt_notices()), 1)
        self.assertEqual(len(self.prompt_followups()), 1)

    def test_unknown_agent_state_does_not_retire_a_pending_permission_prompt(self) -> None:
        self.panes["unit-one"].update(agent_status="blocked", pane=EDIT_PROMPT)
        self.assertEqual(self.tick(START).returncode, 0)
        saved = self.prompt_state().read_bytes()
        self.panes["unit-one"]["agent_status"] = "future-state"
        with mock.patch.object(stall_watch, "end_prompt", side_effect=AssertionError("unknown is not settled")):
            self.assertEqual(self.tick(START + 10).returncode, 0)
        self.assertEqual(self.prompt_state().read_bytes(), saved)
        self.assertEqual(self.prompt_followups(), [])

    def test_a_stale_launch_in_an_empty_pane_preserves_another_units_prompt(self) -> None:
        self.panes["unit-one"].update(agent_status="blocked", pane=EDIT_PROMPT)
        self.assertEqual(self.tick(START).returncode, 0)
        saved = self.prompt_state().read_bytes()
        other = unit_membership("showrunner", "unit-two")
        place = herdr.HerdrPlace("agents", "w1:p1")
        launch = pane_record.launch(place.pane, unit_session("unit-one"), str(self.root), {}, ["claude"])
        shell = herdr.HerdrProcess(991001, place, {"CLAUDE_CODE_SESSION_ID": other.current_session},
                                   "zsh", str(self.root))
        with (mock.patch.object(herdr, "live_sessions", return_value=[{"name": place.session}]),
              mock.patch.object(pane_reader.HerdrReader, "listed", return_value=[{"pane_id": place.pane}]),
              mock.patch.object(pane_reader.HerdrReader, "result", return_value={"process_info": {
                  "shell_pid": shell.pid, "foreground_process_group_id": shell.pid,
                  "foreground_processes": [{"pid": shell.pid, "argv": ["zsh"]}],
              }})):
            observed = tuple(item for item in unit_lookup._herdr_labeled(  # pyright: ignore[reportPrivateUsage]
                {}, unit_lookup.ClaudeRegistryEvidence({}, unit_lookup.RecordsRead()), [shell])
                             if isinstance(item, unit_lookup.LabeledSession))
        with (mock.patch.object(herdr, "shared_session", return_value=place.session),
              mock.patch.object(unit_lookup, "observed_session_labels",
                                return_value=session_staff.SessionLabelObservations(observed)),
              mock.patch.object(session_staff, "member_sources",
                                return_value=session_staff.MemberSources((launch,))),
              mock.patch.object(stall_watch, "end_prompt", wraps=stall_watch.end_prompt) as retire,
              mock.patch.object(stall_watch, "read_place") as read_pane):
            self.assertEqual(unit_lookup.checked_unit("showrunner", "unit-one"),
                             unit_lookup.ProvedAbsentUnit(session_staff.NoUnitPane()))
            result = self.tick(START + 10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(cast(stall_watch.WatchedUnit, call.args[0]).name != "unit-one"
                            for call in retire.call_args_list))
        read_pane.assert_not_called()
        self.assertEqual(self.prompt_state().read_bytes(), saved)
        self.assertEqual(self.prompt_followups(), [])

    def test_a_missing_process_start_reports_an_unknown_owner_and_preserves_the_prompt(self) -> None:
        self.panes["unit-one"].update(agent_status="blocked", pane=EDIT_PROMPT)
        self.assertEqual(self.tick(START).returncode, 0)
        saved = self.prompt_state().read_bytes()
        pid = int(self.panes["unit-one"]["pid"])
        path = self.sessions / f"{pid}.json"
        fields = cast(dict[str, object], json.loads(path.read_text()))
        del fields["procStart"]
        _ = path.write_text(json.dumps(fields))
        result = self.tick(START + 10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"stall-watch: unit-one: the session record of pid {pid} has no recorded process start",
                      result.stderr)
        self.assertEqual(self.prompt_state().read_bytes(), saved)
        self.assertEqual(self.prompt_followups(), [])

    def test_a_prompt_answered_during_the_owner_grace_never_pushes(self) -> None:
        _ = self.watch_settings(prompt_grace_seconds="120")
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        self.tell_prompt_owner(START + 60)
        self.panes["unit-one"]["agent_status"] = "idle"
        self.panes["unit-one"]["pane"] = "— done: permission answered\n"
        self.assertEqual(self.tick(START + 90).returncode, 0)
        self.assertEqual(self.tick(START + 900).returncode, 0)
        self.assertEqual(len(self.prompt_notices()), 1)
        self.assertEqual(self.prompt_followups(), [])
        self.assertFalse(self.prompt_state().exists())

    def test_the_grace_is_reread_from_the_person_edited_file(self) -> None:
        _ = self.watch_settings(prompt_grace_seconds="600")
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        self.tell_prompt_owner(START + 60)
        told = START + 60
        self.assertEqual(self.tick(told + 120).returncode, 0)
        self.assertEqual(self.prompt_followups(), [])
        _ = self.watch_settings(prompt_grace_seconds="120")
        self.assertEqual(self.tick(told + 120).returncode, 0)
        self.assertEqual([item["to"] for item in self.prompt_followups()], ["user"])
        self.assertEqual(len(self.prompt_notices()), 1)

    def test_a_permanently_failed_owner_notice_cannot_delay_the_user_alert(self) -> None:
        _ = self.watch_settings(prompt_grace_seconds="120")
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        _ = self.tick(START)
        _ = self.fail_file.write_text(json.dumps([f"uds:{self.root / '54c9fdb8-6dfc-55dd-8242-a523c2e9f81f.sock'}"]))
        for offset in (60, 179):
            failed = self.tick(START + offset)
            self.assertIn("prompt-owner", failed.stderr)
            self.assertEqual(self.prompt_followups(), [])
        self.assertEqual(self.tick(START + 180).returncode, 0)
        self.assertEqual([item["to"] for item in self.prompt_followups()], ["user"])
        prompt = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        self.assertNotIn("told", prompt)
        _ = self.tick(START + 240)
        self.assertEqual(len(self.prompt_notices()), 4)
        self.assertEqual(len(self.prompt_followups()), 1)

    def test_invalid_or_missing_grace_alerts_a_still_blocked_prompt(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        for setting in ("invalid", "missing"):
            with self.subTest(setting=setting):
                self.prompt_state().unlink(missing_ok=True)
                _ = self.tick(START)
                self.write_grace_fault(setting)
                before = len(self.prompt_followups())
                result = self.tick(START + 60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("using zero prompt grace", result.stderr)
                self.assertEqual(len(self.prompt_followups()), before + 1)
                self.assertEqual(self.prompt_followups()[-1]["to"], "user")
        self.assertEqual(len(self.prompt_notices()), 2)

    def test_stop_retires_a_transferred_units_current_production_key(self) -> None:
        from scripts.agents import pane_record
        from scripts.agents import pane_record as staff_launches

        self.configure({"showrunner": ["unit-one"], "receiver": []})
        row = unit_membership("showrunner", "unit-one")
        receiver = showrunner_relationship("receiver")
        _ = staff.move(row.id, staff.ReportsTo(receiver.id))
        launches = self.root / "launches"
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(pane_record, "RECORD_DIR", launches),
              mock.patch.object(staff_launches, "RECORD_DIR", launches),
              mock.patch.object(showrunners, "NOTIFIER_STATE_DIR", self.notifier),
              mock.patch.object(herdr, "shared_session", return_value="agents"),
              mock.patch.multiple(stall_watch, STATE_DIR=self.state, SEND=self.bin / "send.py")):
            launch = pane_record.launch("w1:p1", "204f532d-a97a-59e7-a6a7-caf86af3f5ee", str(self.root),
                {('' + 'SHOWRUNNER_' + 'UNIT'): "showrunner", ('' + 'SHOWRUNNER_' + 'UNIT_ID'): "unit-one", "STAFF_ID": row.id},
                ["claude", "-n", "unit-one"])
            pane_record.write("agents", launch)
            self.state.mkdir()
            path = stall_watch.watched_staff_unit("receiver", "unit-one", row).prompt_path
            stall_watch.save_prompt(path, stall_watch.PromptWait(
                session_id="204f532d-a97a-59e7-a6a7-caf86af3f5ee", created=START, key=PROMPT_KEY,
                since=START, alerted=True, tool="tool", retiring=False))
            stall_watch.retire_session_prompt("204f532d-a97a-59e7-a6a7-caf86af3f5ee")
            self.assertTrue(path.exists())
            self.assertEqual(self.sent(), [])
            pending = stall_watch.cancellation_requests()
            self.assertEqual(len(pending.deliveries), 1)
            stall_watch.send_all(pending.deliveries, START)
            stall_watch.finish_cancellations(pending.requests)
            self.assertFalse(path.exists())
        self.assertEqual(self.sent(), [{**RETIRE, "key": PROMPT_KEY}])

    def test_a_resume_during_a_running_tick_retires_the_observation_then_observes_the_new_prompt(self) -> None:
        self.environment["CLAUDE_CODE_SESSION_ID"] = ""
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        transcript = self.projects / "project/204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        _ = transcript.write_text(tool_call("Edit", {"file_path": "note.txt"}, START - 30))
        from scripts.accounts import accounts
        from scripts.agents import stop_resume
        destination = accounts.MoveTargetReady(accounts.NamedAccount("claude2", self.root / ".claude2"))
        wall = [float(START)]
        # Observation starts before stop/resume, even when pane reading finishes afterwards.
        def resumed(session: str, **options: object) -> stop_resume.ClaudeUp:
            self.assertEqual(session, "204f532d-a97a-59e7-a6a7-caf86af3f5ee")
            self.assertEqual(options["why"], "account move")
            wall[0] = START + 2
            return stop_resume.ClaudeUp(session, "w1:p1", "claude2")
        def resume_during_inspection(*arguments: object, **keywords: object) -> str:
            self.assertTrue(arguments)
            self.assertTrue(keywords)
            wall[0] = START + 1
            self.assertIsInstance(stop_resume.move("204f532d-a97a-59e7-a6a7-caf86af3f5ee", "claude2", why="account move"),
                                  stop_resume.ClaudeUp)
            return EDIT_PROMPT
        with (mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ""}),
              mock.patch.object(time, "time", side_effect=lambda: wall[0]),
              mock.patch("scripts.production.stall_watch.STATE_DIR", self.state),
              mock.patch.object(accounts, "check_move_target", return_value=destination),
              mock.patch.object(stop_resume, "_record_launches"),
              mock.patch.object(stop_resume, "running_on_account", return_value=sessions.SessionNotLive()),
              mock.patch.object(stop_resume, "_stop", return_value=stop_resume.NotRunning("204f532d-a97a-59e7-a6a7-caf86af3f5ee")),
              mock.patch.object(stop_resume, "resume", side_effect=resumed),
              mock.patch.object(stall_watch, "read_place", side_effect=resume_during_inspection)):
            self.assertEqual(self.tick(START).returncode, 0)
        prompt = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        self.assertEqual((prompt["session_id"], prompt["created"], prompt["since"], prompt["key"]),
                         ("204f532d-a97a-59e7-a6a7-caf86af3f5ee", START, START - 30, PROMPT_KEY))
        self.assertEqual(self.tick(START + 60).returncode, 0)
        self.assertFalse(self.prompt_state().exists(), "the observation that straddled stop is retired")
        with mock.patch.object(time, "time", return_value=START + 61):
            self.assertEqual(self.tick(START + 61).returncode, 0)
        prompt = cast(stall_watch.PromptWait, json.loads(self.prompt_state().read_text()))
        self.assertFalse(prompt["retiring"])
        self.assertEqual(prompt["created"], START + 61, "the next pass observes the resumed prompt afresh")
        self.assertEqual(list(self.state.glob("*.prompt.cancel.json")), [])
        self.assertEqual([item for item in self.sent() if item.get("command") == "retire"], [RETIRE])
        self.assertEqual(len(self.prompt_notices()), 1)
        self.assertEqual(len(self.prompt_followups()), 2)

    def test_a_stop_after_status_read_retires_the_observation_even_after_labels_and_launch_disappear(self) -> None:
        self.environment["CLAUDE_CODE_SESSION_ID"] = ""
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        transcript = self.projects / "project/204f532d-a97a-59e7-a6a7-caf86af3f5ee.jsonl"
        _ = transcript.write_text(tool_call("Edit", {"file_path": "note.txt"}, START - 300))
        wall = [float(START)]

        def stop_after_status(*arguments: object, **keywords: object) -> str:
            self.assertTrue(arguments)
            self.assertTrue(keywords)
            wall[0] = START + 1
            self.stop_unit().unlink()
            self.panes.clear()
            return "blocked"

        with (mock.patch.object(time, "time", side_effect=lambda: wall[0]),
              mock.patch.object(stall_watch, "agent_status", side_effect=stop_after_status)):
            self.assertEqual(self.tick(START + 200).returncode, 0)
        self.assertTrue(self.prompt_state().exists())
        self.assertEqual(self.tick(START + 201).returncode, 0)
        self.assertFalse(self.prompt_state().exists())
        self.assertEqual(list(self.state.glob("*.prompt.cancel.json")), [])
        self.assertEqual([item["key"] for item in self.prompt_followups()], [PROMPT_KEY, PROMPT_KEY])
        self.assertEqual(self.prompt_followups()[-1], RETIRE)
        self.assertEqual(len(self.prompt_notices()), 1)
        before = self.sent()
        self.assertEqual(self.tick(START + 202).returncode, 0)
        self.assertEqual(self.sent(), before)

    def test_a_legacy_orphan_cannot_block_a_stopped_units_retirement_after_launch_deletion(self) -> None:
        self.panes["unit-one"].update(pane=EDIT_PROMPT, agent_status="blocked")
        self.assertEqual(self.tick(START).returncode, 0)
        orphan = self.state / "aaa-orphan.prompt.json"
        orphan_key = "stall-watch:prompt:retired:orphan"
        _ = orphan.write_text(json.dumps({"since": START, "alerted": True, "key": orphan_key}))
        launch = self.stop_unit()
        launch.unlink()
        self.panes.clear()
        result = self.tick(START + 1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.count(str(orphan)), 1)
        self.assertCountEqual(self.prompt_followups(), [RETIRE, {**RETIRE, "key": orphan_key}])
        self.assertFalse(orphan.exists(), "the orphan itself must be retired, not just skipped")
        self.assertFalse(self.prompt_state().exists())
        self.assertEqual(list(self.state.glob("*.prompt.cancel.json")), [])
        before = self.sent()
        self.assertEqual(self.tick(START + 2).returncode, 0)
        self.assertEqual(self.sent(), before)
        self.assertEqual(len(self.prompt_notices()), 0)

    def test_locked_tick_exits_without_sending(self) -> None:
        _ = self.tick(START)
        with (self.state / "lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.tick(START + 300)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.sent(), [])

    def test_failed_process_snapshot_keeps_pane_state_and_sends_pending_work_by_deadline(self) -> None:
        self.panes["unit-one"]["agent_status"] = "blocked"
        self.panes["unit-one"]["pane"] = EDIT_PROMPT
        self.assertEqual(self.tick(START).returncode, 0)
        saved = self.prompt_state().read_bytes()
        idle = next(path for path in self.state.glob("*.json") if path.suffixes == [".json"])
        saved_idle = idle.read_bytes()
        old = self.state / "old.prompt.json"
        stall_watch.save_prompt(old, stall_watch.PromptWait(session_id="stopped", created=START,
            key="old-alert", since=START, alerted=True, tool="", retiring=True))
        _ = self.watch_settings(prompt_grace_seconds="0", delivery_reserve_seconds="0.6",
                            sender_cleanup_seconds="0.2", sender_batch_seconds="1")
        relay = self.state / "pending.json"
        original = stall_watch.tick
        for fault in ("timeout", "exit"):
            with self.subTest(fault=fault):
                executable(self.bin / "ps", f"#!/usr/bin/env python3\nimport time\ntime.sleep({TEST_HANG_GUARD_SECS})\n"
                           if fault == "timeout" else "#!/bin/sh\nexit 7\n")
                began = time.monotonic()
                deadline = began + 1.5

                def bounded_tick(now: float, *, deadline: float) -> int:
                    return original(now, deadline=min(deadline, began + 1.5))

                stall_watch.save_stretch(relay, stall_watch.Stretch(pane_hash="pending", since=START,
                    bump_sent=False, tell_sent=False, reported_status=""))
                before = len(self.sent())
                pending = [stall_watch.Delivery(old, "retire", [sys.executable,
                    str(self.bin / "send.py"), "retire", "--key", "old-alert"]),
                    stall_watch.Delivery(relay, "bump", [sys.executable, str(self.bin / "send.py"),
                        "--key", "pending-relay", "--to", "fake", "--text", "pending"])]
                # The pending retire is independent of process liveness; inspection is not.
                with (mock.patch.object(stall_watch, "tick", side_effect=bounded_tick),
                      mock.patch.object(stall_watch, "reconcile_prompts", return_value=pending)):
                    result = self.tick(START + 300, real_ps=True)
                self.assertLessEqual(time.monotonic(), deadline)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stderr.count("stall-watch: process snapshot:"), 1, result.stderr)
                self.assertEqual(self.prompt_state().read_bytes(), saved)
                self.assertEqual(idle.read_bytes(), saved_idle)
                self.assertFalse(old.exists())
                deliveries = {item["key"]: item for item in self.sent()[before:]}
                self.assertEqual(set(deliveries), {"old-alert", "pending-relay"})
                self.assertEqual(deliveries["old-alert"]["command"], "retire")
                self.assertTrue(stall_watch.saved_stretch(relay)["bump_sent"])
        with (mock.patch.dict(os.environ, self.environment),
              mock.patch.object(stall_watch, "PS", str(self.bin / "missing-ps"))):
            snapshot = stall_watch.processes(deadline=time.monotonic() + 1)
        self.assertIsInstance(snapshot, stall_watch.ProcessSnapshotFailure)

    def test_sender_timeout_kills_a_grandchild_holding_the_output_pipe(self) -> None:
        script = self.root / "relay.py"
        pid_file = self.root / "grandchild.pid"
        lifeline = self.root / "grandchild-lifeline"
        os.mkfifo(lifeline)
        _ = script.write_text("import subprocess, sys\n"
            + "child = subprocess.Popen([sys.executable, '-c', 'import sys; open(sys.argv[1], \"rb\").read()', sys.argv[2]])\n"
            + "open(sys.argv[1], 'w').write(str(child.pid))\n"
            + "child.wait()\n")
        state = self.root / "retiring.prompt.json"
        _ = state.write_text("saved retire state\n")
        _ = self.watch_settings(sender_batch_seconds="0.4", sender_cleanup_seconds="0.4")
        errors = io.StringIO()
        command = [sys.executable, str(script), str(pid_file), str(lifeline)]
        processes: list[ManagedProcess[str]] = []
        real_start = cast(Callable[..., subprocess.Popen[str]], subprocess.Popen)

        def start(argv: list[str], *arguments: object, **options: object) -> subprocess.Popen[str] | ManagedProcess[str]:
            if argv != command:
                return real_start(argv, *arguments, **options)
            self.assertIs(options["start_new_session"], True)
            child = self.enterContext(launch(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
            processes.append(child)
            self.addCleanup(child.wait, timeout=TEST_HANG_GUARD_SECS)
            return child

        began = time.monotonic()
        deadline = began + 1.5
        with ExitStack() as cleanup:
            _ = cleanup.enter_context(lifeline.open("r+b", buffering=0))
            _ = cleanup.callback(lifeline.unlink)
            with (mock.patch.dict(os.environ, self.environment), redirect_stderr(errors),
                  mock.patch.object(subprocess, "Popen", side_effect=start),
                  mock.patch.object(stall_watch, "retry_cases")):
                stall_watch.send_all([stall_watch.Delivery(state, "retire", command)], START, deadline=deadline)
            self.assertLessEqual(time.monotonic(), deadline)
            self.assertEqual(errors.getvalue(), "stall-watch: retire: send timeout\n")
            self.assertEqual(state.read_text(), "saved retire state\n")
            self.assertTrue(pid_file.exists(), "the relay must start its pipe-holding descendant")
            pid = int(pid_file.read_text())
            try:
                descriptor = os.pidfd_open(pid)
            except ProcessLookupError:
                pass
            else:
                try:
                    _ = select.select([descriptor], [], [], max(0, deadline - time.monotonic()))
                finally:
                    os.close(descriptor)
            # A zombie is dead, awaiting the machine's init reaper, and cannot hold pipes.
            status = subprocess.run(["ps", "-p", str(pid), "-o", "stat="],
                capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
            self.assertTrue(not status.stdout.strip() or status.stdout.strip().startswith("Z"), status.stdout)
            self.assertIsNotNone(processes[0].returncode)

    def test_invalid_sender_limits_recover_and_deliver_pending_work(self) -> None:
        git_environment = fixture_git_environment(self.root)
        _ = subprocess.run(["git", "-C", str(self.root), "init", "-q"], env=git_environment, check=True,
                           capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        _ = commit_repository(self.root, "Set sender limits", "stall_watch.conf", env=git_environment)
        reads = self.root / "reads"
        self.enterContext(conf_reads.record_reads(reads))
        self.environment["CONF_READ_LOG"] = str(reads)
        for key in ("sender_cleanup_seconds", "sender_batch_seconds"):
            for value in ("oops", "nan", "0"):
                with self.subTest(key=key, value=value):
                    _ = self.watch_settings(prompt_grace_seconds="120", delivery_reserve_seconds="0.5",
                                            **{key: value})
                    retiring = self.state / "old.prompt.json"
                    stall_watch.save_prompt(retiring, stall_watch.PromptWait(session_id="stopped",
                        created=START, key="old-alert", since=START, alerted=True, tool="", retiring=True))
                    relay = self.state / "pending.json"
                    stall_watch.save_stretch(relay, stall_watch.Stretch(pane_hash="pending", since=START,
                        bump_sent=False, tell_sent=False, reported_status=""))
                    pending = [stall_watch.Delivery(retiring, "retire", [sys.executable,
                        str(self.bin / "send.py"), "retire", "--key", "old-alert"]),
                        stall_watch.Delivery(relay, "bump", [sys.executable, str(self.bin / "send.py"),
                            "--key", "pending-relay", "--to", "fake", "--text", "pending"])]
                    original = stall_watch.tick
                    began = time.monotonic()
                    deadline = began + 5

                    def bounded_tick(now: float, *, deadline: float) -> int:
                        return original(now, deadline=min(deadline, began + 5))

                    before = len(self.sent())
                    with (mock.patch.object(stall_watch, "tick", side_effect=bounded_tick),
                          mock.patch.object(stall_watch, "reconcile_prompts", return_value=pending),
                          mock.patch.object(stall_watch, "sender_configuration",
                                            wraps=stall_watch.sender_configuration) as configuration):
                        result = self.tick(START)
                    self.assertLessEqual(time.monotonic(), deadline)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(configuration.call_count, 1)
                    self.assertEqual(result.stderr.count("stall-watch: sender config:"), 1, result.stderr)
                    self.assertIn(key, result.stderr)
                    self.assertNotIn("process snapshot:", result.stderr)
                    self.assertFalse(retiring.exists())
                    self.assertTrue(stall_watch.saved_stretch(relay)["bump_sent"])
                    self.assertEqual({item["key"] for item in self.sent()[before:]},
                                     {"old-alert", "pending-relay"})
        self.assertIn("stall_watch", reads.read_text().splitlines())

    def test_sender_batch_and_cleanup_budgets_are_reread_from_config(self) -> None:
        for batch, cleanup, delivered in (("0.1", "0.1", False), ("1", "0.1", True),
                                          ("1", "0.75", False)):
            with self.subTest(batch=batch, cleanup=cleanup):
                _ = self.watch_settings(sender_batch_seconds=batch, sender_cleanup_seconds=cleanup)
                state = self.root / "retire-me.prompt.json"
                stall_watch.save_prompt(state, stall_watch.PromptWait(session_id="retired", created=START,
                    key="old", since=START, alerted=True, tool="", retiring=True))
                errors = io.StringIO()
                clock = [0.0]
                deadline = 0.8

                def relay_finishes(process: subprocess.Popen[str], work_deadline: float,
                                   cleanup_deadline: float) -> subprocess.CompletedProcess[str] | stall_watch.CommandFailure:
                    if work_deadline < 0.2:
                        clock[0] = cleanup_deadline
                        return stall_watch.CommandFailure("timeout")
                    clock[0] = 0.2
                    return subprocess.CompletedProcess(process.args, 0, "", "")

                with (mock.patch.dict(os.environ, self.environment), redirect_stderr(errors),
                      mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
                      mock.patch.object(subprocess, "Popen", return_value=mock.Mock(args=["relay"])),
                      mock.patch.object(stall_watch, "finish_process", side_effect=relay_finishes),
                      mock.patch.object(stall_watch, "retry_cases")):
                    stall_watch.send_all([stall_watch.Delivery(state, "retire",
                        ["relay"])], START, deadline=deadline)
                    self.assertLessEqual(time.monotonic(), deadline)
                self.assertEqual(state.exists(), not delivered)
                self.assertEqual(errors.getvalue(), "" if delivered else "stall-watch: retire: send timeout\n")

    def test_three_stalled_units_start_slow_sends_together(self) -> None:
        _ = self.unit("unit-two")
        _ = self.unit("unit-three")
        self.configure({"showrunner": ["unit-one", "unit-two", "unit-three"]})
        _ = self.tick(START)
        address = self.root / "send-barrier.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener, ThreadPoolExecutor(max_workers=1) as server:
            listener.bind(str(address))
            listener.listen(6)
            listener.settimeout(TEST_HANG_GUARD_SECS)

            def release() -> None:
                with ExitStack() as peers:
                    connections = [peers.enter_context(listener.accept()[0]) for _ in range(6)]
                    for connection in connections:
                        connection.sendall(b"+")

            event = server.submit(release)
            self.environment["STALL_TEST_SEND_BARRIER"] = str(address)
            try:
                result = self.tick(START + 300)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "", "every sender must complete the concurrency barrier")
                self.assertEqual(len(self.sent()), 6)
                event.result(timeout=TEST_HANG_GUARD_SECS)
            finally:
                with suppress(OSError):
                    listener.shutdown(socket.SHUT_RDWR)

    def test_bad_unheld_history_header_and_tail_do_not_affect_units(self) -> None:
        scan = unit_runs.held_by_session

        def damage() -> dict[str, list[str]]:
            folders = scan()
            _ = (self.root / "history/runs/unheld.jsonl").write_bytes(b"not JSON\n\xff\n")
            return folders

        with (mock.patch.object(unit_runs, "held_by_session", side_effect=damage),
              mock.patch.object(unit_lookup, "read_run_states", side_effect=AssertionError("eager history read"))):
            result = self.tick(START)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["inspected showrunner/unit-one: fresh"])
        self.assertEqual(self.sent(), [])

    def test_a_failed_session_scan_ends_the_tick_and_the_next_tick_scans_again(self) -> None:
        with (mock.patch.object(unit_lookup, "observed_session_labels", side_effect=OSError("fixture scan failed")) as scans,
              mock.patch.object(showrunners, "registered_showrunners") as discovery):
            first = self.tick(START)
            second = self.tick(START + 60)
        self.assertEqual(scans.call_count, 2)
        discovery.assert_not_called()
        for result in (first, second):
            self.assertIn("fixture scan failed", result.stderr)
            self.assertNotIn("inspected ", result.stdout)
        self.assertEqual(self.sent(), [])


if __name__ == "__main__":
    _ = unittest.main()

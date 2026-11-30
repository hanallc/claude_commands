"""Check when direct code edits send a phone push."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from contextlib import AbstractContextManager, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from importlib import import_module
from io import StringIO
from pathlib import Path
from typing import TypedDict, cast, final, override
from unittest.mock import ANY, Mock, patch

from scripts.production import staff
from scripts.production.staff_test_support import fixture_runtime_id
from scripts.production.test_holds import write_holds_config


START = datetime(2026, 11, 30, 12, tzinfo=timezone.utc).timestamp()
DEADLINE_EDITS = (0, 1, 2, 120, 180, 240, 301, 302)
DIRECTOR = fixture_runtime_id("watch-director")
SHOWRUNNER = fixture_runtime_id("watch-showrunner")
WORKER = fixture_runtime_id("watch-worker")
HOOK = import_module("scripts.hooks.post-tool-use-self-edit-watch")


class WatchState(TypedDict):
    edit_times: list[float]
    clock_start: float | None
    push_sent: bool


@final
class SelfEditWatchTests(unittest.TestCase):
    root: Path = Path()
    state_home: Path = Path()
    registry: Path = Path()
    fast_track: Path = Path()

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.send = Mock(return_value=None)

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state_home = self.root / "state"
        self.state_home.mkdir()
        self.registry = self.state_home / "holds.json"
        _ = self.registry.write_text("[]", encoding="utf-8")
        config = self.root / "config"
        write_holds_config(config)
        self.fast_track = self.state_home / "fast-track"
        self.fast_track.mkdir()
        staff_file = self.root / "staff.json"
        run = self.root / "fixture-run"
        run.mkdir()
        _ = (run / "director").write_text(DIRECTOR + "\n", encoding="utf-8")
        director = staff.StaffRow(staff.StaffId(DIRECTOR), "unit", "director", staff.StaffRoot(),
                                  current_session=staff.StaffId(DIRECTOR), run=staff.OpenRun(run),
                                  unit_type=staff.UnitDetails("direct"))
        worker = staff.StaffRow(staff.StaffId(WORKER), "worker", "worker", staff.ReportsTo(director.id),
                                current_session=staff.StaffId(WORKER))
        _ = staff_file.write_text(json.dumps({"schema": 2, "rows": [director.to_json(), worker.to_json()]}),
                                  encoding="utf-8")
        notifier = self.state_home / "notifier"
        report = notifier / "showrunner-watch"
        report.mkdir(parents=True)
        _ = (report / "conf").write_text(f"TARGET=session:{SHOWRUNNER}\n", encoding="utf-8")
        _ = (report / "state").write_text("ENABLED=1\n", encoding="utf-8")
        _ = self.enterContext(cast(AbstractContextManager[object], patch.dict(os.environ, {
            "HOME": str(self.root),
            "XDG_STATE_HOME": str(self.state_home),
            "CONF_DIR": str(config),
            "FAST_TRACK_STATE_DIR": str(self.fast_track),
            "NOTIFIER_STATE_DIR": str(notifier),
            "STAFF_FILE": str(staff_file),
        }, clear=True)))
        _ = self.enterContext(patch.object(HOOK, "send_push", new=self.send))
        process = cast(Mock, self.enterContext(patch.object(subprocess, "Popen", side_effect=AssertionError(
            "Recording an edit started a subprocess.",
        ))))
        self.addCleanup(process.assert_not_called)

    def state_path(self, session: str = DIRECTOR) -> Path:
        return self.state_home / "holds-watch" / f"{session}.json"

    def state(self, session: str = DIRECTOR) -> WatchState:
        return cast(WatchState, json.loads(self.state_path(session).read_text(encoding="utf-8")))

    def invoke(self, seconds: int, tool: str, inputs: dict[str, object], session: str) -> str:
        payload = {"hook_event_name": "PostToolUse", "session_id": session, "cwd": str(self.root),
                   "tool_name": tool, "tool_input": inputs, "tool_response": {}}
        output, errors = StringIO(), StringIO()
        main = cast(Callable[[], int | None], getattr(HOOK, "main"))
        with (patch("time.time", return_value=START + seconds), patch("sys.stdin", StringIO(json.dumps(payload))),
              redirect_stdout(output), redirect_stderr(errors)):
            result = main()
        self.assertIn(result, (0, None))
        self.assertEqual(output.getvalue(), "")
        return errors.getvalue()

    def edit(self, seconds: int, path: str = "src/main.py", *, tool: str = "Edit", session: str = DIRECTOR) -> None:
        errors = self.invoke(seconds, tool, {"file_path": str(self.root / path)}, session)
        self.assertEqual(errors, "")

    def reach_deadline(self, start: int = 0) -> None:
        for seconds in DEADLINE_EDITS:
            self.edit(start + seconds)

    def add_hold(self) -> None:
        active = {
            "id": "watch-fixture-hold", "scope": "workers", "quote": "Pause the fixture workers.",
            "source": str(self.root / "request.jsonl"), "verified_date": "2026-11-30",
            "start": "2026-11-30T11:59:00+00:00", "end": "2026-11-30T12:30:00+00:00",
        }
        _ = self.registry.write_text(json.dumps([active]), encoding="utf-8")

    def test_below_limit_records_director_edits_without_a_push(self) -> None:
        script = self.root / "scripts/lib/py"
        script.parent.mkdir(parents=True)
        _ = script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        for path in (
            "src/main.py",
            "src/module.cjs",
            "scripts/lib/py",
        ):
            with self.subTest(path=path):
                self.state_path().unlink(missing_ok=True)
                self.edit(0, tool="Edit")
                self.edit(1, path, tool="MultiEdit")
                self.assertEqual(self.state()["edit_times"], [START, START + 1])
                self.assertIsNone(self.state()["clock_start"])
                self.send.assert_not_called()

    def test_push_at_deadline_once_per_episode(self) -> None:
        for seconds in (0, 1, 2):
            self.edit(seconds)
        self.assertEqual(self.state()["clock_start"], START + 2)
        for seconds in (120, 180, 240, 301):
            self.edit(seconds)
        self.send.assert_not_called()
        self.edit(302)
        self.send.assert_called_once_with("director", 5, 5, key=ANY)
        self.assertTrue(self.state()["push_sent"])
        for seconds in (360, 420, 480, 540, 600, 660):
            self.edit(seconds)
        self.send.assert_called_once()
        self.reach_deadline(961)
        self.assertEqual(self.send.call_count, 2)

    def test_hold_or_no_worker_mode_keeps_the_clock_inactive(self) -> None:
        quota = self.state_home / "quota_alert.json"
        for condition in ("hold", "no-worker mode", "unreadable registry"):
            with self.subTest(condition=condition):
                self.state_path().unlink(missing_ok=True)
                _ = self.registry.write_text("[]", encoding="utf-8")
                if condition == "hold":
                    self.add_hold()
                if condition == "unreadable registry":
                    _ = self.registry.write_text("{}", encoding="utf-8")
                _ = quota.write_text(json.dumps({"no_worker_mode": condition == "no-worker mode"}), encoding="utf-8")
                for seconds in DEADLINE_EDITS:
                    errors = self.invoke(seconds, "Edit", {"file_path": str(self.root / "src/main.py")}, DIRECTOR)
                    expected = (f"warning: cannot read {self.registry}: expected a list of holds\n"
                                if condition == "unreadable registry" and seconds >= 2 else "")
                    self.assertEqual(errors, expected)
                    if seconds == 2:
                        self.assertEqual(self.state()["edit_times"], [START, START + 1, START + 2])
                        self.assertIsNone(self.state()["clock_start"])
                self.assertIsNone(self.state()["clock_start"])
                self.send.assert_not_called()

    def test_document_memory_and_pending_fast_track_edits_do_not_count(self) -> None:
        record = {"unit": "watch", "commit": "1" * 40, "why": "Repair the fixture.", "patch_sha256": "2" * 64,
                  "time": "2026-11-30T12:00:00+00:00", "review": "pending", "repo": str(self.root),
                  "paths": ["src/fast.py"]}
        _ = (self.fast_track / "records.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
        (self.root / "src").mkdir()
        (self.root / "memory").mkdir()
        _ = (self.root / "memory/x.py").write_text("count = 0\n", encoding="utf-8")
        self.edit(0, tool="Write")
        for seconds, path in enumerate((
            "README.md", "docs/plans/example.py", "docs/as-built/example.py", "memory/example.py", "src/fast.py",
            "src/../memory/x.py",
        ), start=1):
            with self.subTest(path=path):
                self.edit(seconds, path)
                self.assertEqual(self.state()["edit_times"], [START])
        self.assertIsNone(self.state()["clock_start"])
        self.send.assert_not_called()

    def test_codex_patch_counts_each_code_file_once_for_a_showrunner(self) -> None:
        command = "\n".join((
            "*** Begin Patch",
            "*** Update File: src/first.py", "@@", "-one", "+two",
            "*** Update File: src/first.py", "@@", "-two", "+three",
            "*** Add File: src/second.rs", "+fn main() {}",
            "*** Add File: docs/plans/sample.md", "+plan",
            "*** End Patch",
        ))
        errors = self.invoke(0, "apply_patch", {"command": command}, SHOWRUNNER)
        self.assertEqual(errors, "")
        self.assertEqual(self.state(SHOWRUNNER)["edit_times"], [START, START])
        self.assertIsNone(self.state(SHOWRUNNER)["clock_start"])
        self.assertFalse(self.state_path().exists())
        self.send.assert_not_called()

    def test_worker_edit_does_not_start_a_watch(self) -> None:
        self.edit(0, session=WORKER)
        self.assertFalse(self.state_path(WORKER).exists())
        self.send.assert_not_called()

    def test_state_error_emits_one_line_and_allows_the_tool(self) -> None:
        _ = self.state_path().parent.write_text("The state path is a file.", encoding="utf-8")
        errors = self.invoke(0, "Edit", {"file_path": str(self.root / "src/main.py")}, DIRECTOR)
        self.assertEqual(len(errors.splitlines()), 1, errors)
        self.send.assert_not_called()


if __name__ == "__main__":
    _ = unittest.main()

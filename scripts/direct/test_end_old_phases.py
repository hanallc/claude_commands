"""Test the end of old open phases that nobody ended."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import time
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast, final, override
from unittest import main, mock

from scripts.direct import end_old_phases, phase_paths, phase_reservation, progress_history, recorder_state, work_record
from scripts.direct.assign_launcher_test_support import AssignLauncherFixture, read_object
from scripts.lib import session_folder, unit_runs
from scripts.lint import ended_work
from scripts.production import staff
from scripts.style import style_ledger


def after_the_keep_time() -> float:
    return time.time() + ended_work.keep_seconds() + ended_work.DAY_SECONDS


def item_ends(items: Iterable[str]) -> dict[str, ended_work.WorkEnd]:
    known: dict[str, ended_work.WorkEnd] = {"L10": datetime(2026, 1, 1, tzinfo=UTC), "L11": ended_work.WorkKeepReason.ITEM_OPEN}
    return {item: known.get(item, ended_work.WorkKeepReason.ITEM_UNKNOWN) for item in items}


@final
class EndOldPhasesTests(AssignLauncherFixture):
    repository: Path = Path()
    commits: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        root = Path(os.environ[session_folder.ROOT_ENV])
        self.session_dir = root / "fixture" / session_folder.UNIT
        self.session_dir.mkdir(parents=True)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"UNIT_RUN_DIR": str(self.session_dir)})))
        _ = cast(object, self.enterContext(mock.patch.object(ended_work, "item_ends", item_ends)))
        _ = staff.set_run(self.native.fixture.parent.id, staff.OpenRun(self.session_dir))
        self.repository = self.home / "repository"
        _ = self.git("init", "-q", str(self.repository))
        self.commits = {}
        for name in ("main", "branch"):
            _ = self.git("-C", str(self.repository), "commit", "-q", "--allow-empty", "-m", name)
            self.commits[name] = self.git("-C", str(self.repository), "rev-parse", "HEAD")
        _ = self.git("-C", str(self.repository), "update-ref", "refs/remotes/origin/main", self.commits["main"])
        self.record("start-run", "--working-dir", str(self.project), "--plan-doc", "plan.md")

    def git(self, *arguments: str) -> str:
        return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *arguments],
                              check=True, capture_output=True, text=True).stdout.strip()

    def start(self, *phases: str) -> None:
        for phase in phases:
            self.record("start-phase", "--phase-id", phase, "--phase-title", phase)

    def state(self) -> dict[str, object]:
        return read_object(self.session_dir / unit_runs.STATE_FILE)

    def recorded(self) -> list[dict[str, object]]:
        path = Path(cast(str, self.state()["history_file"]))
        return [cast(dict[str, object], json.loads(line)) for line in path.read_text().splitlines()]

    def add_event(self, phase: str, event_type: str, **fields: object) -> None:
        record = next(opened for opened in recorder_state.open_phases(self.state()) if opened["id"] == phase)
        event = {"schema_version": progress_history.SCHEMA_VERSION, "event_type": event_type, "phase_id": phase,
                 "phase_instance_id": record["instance_id"], "timestamp_epoch": record["started_at"], **fields}
        with Path(cast(str, self.state()["history_file"])).open("a") as history:
            _ = history.write(json.dumps(event) + "\n")

    def checkpoint(self, phase: str, commit: str, repository: str) -> None:
        self.add_event(phase, "checkpoint", event_id=phase, checkpoint_commit=commit, checkpoint_repository=repository)

    def answers(self, *options: str) -> list[str]:
        later = after_the_keep_time()
        with (contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as errors,
              mock.patch.object(end_old_phases, "clock", return_value=later)):
            code = end_old_phases.main([str(self.native.fixture.parent.id), *options])
        self.assertEqual(code, 0, errors.getvalue())
        return output.getvalue().splitlines()

    def test_each_old_phase_gets_the_first_answer_that_fits(self) -> None:
        self.start("none", "l10", "l11", "l12", "merged", "unmerged", "lost", "claimed", "waits", "current")
        self.checkpoint("merged", self.commits["main"], str(self.repository))
        self.checkpoint("unmerged", self.commits["branch"], str(self.repository))
        self.checkpoint("lost", "0" * 40, str(self.repository))
        _ = (phase_paths.phase_directory(self.session_dir, "claimed") / phase_reservation.STATE_FILE).write_text(
            '{"kind":"active","reservation_id":"R1"}\n')
        self.add_event("waits", "wait_started", wait_id="W1")
        started = {opened["id"]: opened["started_at"] for opened in recorder_state.open_phases(self.state())}
        current = self.state()["phase"]
        main_commit, branch = self.commits["main"][:10], self.commits["branch"][:10]
        unit = self.native.fixture.parent.name
        no_work = f"no work in {ended_work.keep_seconds() // ended_work.DAY_SECONDS} days"
        expected = [f"{unit}  {line}" for line in (
            f"none  ends as dropped: {no_work}",
            "l10  ends as completed: L10 is Closed",
            "l11  stays open: L11: its List item is not Closed",
            "l12  stays open: L12: the List cannot find its item",
            f"merged  ends as completed: commit {main_commit} is on main",
            f"unmerged  stays open: commit {branch} is not on main",
            f"lost  stays open: Git cannot tell if commit {'0' * 10} is on main",
            "claimed  stays open: it holds a file claim",
            "waits  stays open: a wait is open",
            "current  stays open: it is the newest open phase")]
        expected.append("7 stays open; 2 ends as completed; 1 ends as dropped")
        before = self.state(), self.recorded()
        self.assertEqual(self.answers("--dry-run"), expected)
        self.assertEqual((self.state(), self.recorded()), before)

        ended_after = datetime.now(UTC)
        self.assertEqual(self.answers(), expected)
        self.assertEqual(recorder_state.read_open_phase_ids(self.session_dir),
                         ["l11", "l12", "unmerged", "lost", "claimed", "waits", "current"])
        self.assertEqual(self.state()["phase"], current)
        finished = {event["phase_id"]: event for event in self.recorded() if event["event_type"] == "phase_finished"}
        self.assertEqual({phase: event["status"] for phase, event in finished.items()},
                         {"none": "stopped", "l10": "completed", "merged": "completed"})
        dropped = [(event["phase_id"], event["reason"]) for event in self.recorded() if event["event_type"] == "phase_dropped"]
        self.assertEqual(dropped, [("none", no_work)])
        for phase, event in finished.items():
            # The phase times end at the last event. The folder keeps its full time from now.
            self.assertLess(cast(float, event["timestamp_epoch"]) - cast(float, started[phase]), 60)
            record = work_record.read(phase_paths.phase_directory(self.session_dir, cast(str, phase)))
            assert isinstance(record, work_record.WorkRecord)
            self.assertGreaterEqual(datetime.fromisoformat(record.end), ended_after.replace(microsecond=0))
        self.assertEqual(self.answers()[-1], "7 stays open; 0 ends as completed; 0 ends as dropped")
        self.start("none")
        record = work_record.read(phase_paths.phase_directory(self.session_dir, "none"))
        assert isinstance(record, work_record.WorkRecord)
        self.assertEqual(record.end, "")

    def test_a_style_phase_ends_as_its_ticket(self) -> None:
        _ = cast(object, self.enterContext(mock.patch.dict(
            os.environ, {"STYLE_LEDGER_STATE_DIR": str(self.home / "style-state")})))
        _ = self.git("init", "-q", str(self.project))
        for phase, ticket in (("1", "501"), ("2", "502"), ("3", "503"), ("4", "504")):
            self.record("start-phase", "--phase-id", phase, "--phase-title", ticket, "--kind", "style")
        # The state of an old phase has no kind. Its work record has the kind.
        self.start("505", "current")
        state = self.state()
        old = next(phase for phase in recorder_state.open_phases(state) if phase["id"] == "505")
        del old["kind"]
        _ = (self.session_dir / unit_runs.STATE_FILE).write_text(json.dumps(state))
        folder = phase_paths.phase_directory(self.session_dir, "505")
        record = work_record.read(folder)
        assert isinstance(record, work_record.WorkRecord)
        work_record.write(folder, replace(record, kind=work_record.WorkKind.STYLE))

        unknown = "stays open: the style ledger cannot tell the state of ticket"
        self.assertEqual([line.split("  ", 2)[2] for line in self.answers("--dry-run")[:-1]],
                         [*(f"{unknown} {ticket}" for ticket in range(501, 506)), "stays open: it is the newest open phase"])

        database = style_ledger.ledger_location(self.project).database
        database.parent.mkdir(parents=True)
        commit = self.commits["main"]
        with contextlib.closing(sqlite3.connect(database)) as connection, connection:
            _ = connection.execute("CREATE TABLE tickets (id TEXT, state TEXT, checkpoint TEXT)")
            _ = connection.executemany("INSERT INTO tickets VALUES (?,?,?)", [
                ("501", "merged", commit), ("502", "dropped", ""), ("503", "checkpointed", commit), ("505", "merged", commit)])
        with mock.patch.object(style_ledger, "ticket_ends", wraps=style_ledger.ticket_ends) as reads:
            answers = self.answers()
        reads.assert_called_once()
        self.assertEqual([line.split("  ", 2)[-1] for line in answers], [
            f"ends as completed: ticket 501 is merged: commit {commit[:10]}",
            "ends as dropped: ticket 502 is dropped in the style ledger",
            "stays open: ticket 503 is checkpointed in the style ledger",
            f"{unknown} 504",
            f"ends as completed: ticket 505 is merged: commit {commit[:10]}",
            "stays open: it is the newest open phase",
            "3 stays open; 2 ends as completed; 1 ends as dropped"])
        finished = {event["phase_id"]: event["status"] for event in self.recorded() if event["event_type"] == "phase_finished"}
        self.assertEqual(finished, {"1": "completed", "2": "stopped", "505": "completed"})
        self.assertEqual([(event["phase_id"], event["reason"]) for event in self.recorded() if event["event_type"] == "phase_dropped"],
                         [("2", "ticket 502 is dropped in the style ledger")])

    def test_a_phase_with_recent_work_gets_no_answer(self) -> None:
        self.start("old", "recent", "current")
        later = after_the_keep_time()
        self.add_event("recent", "activity_finished", timestamp_epoch=later)
        self.assertEqual([phase.id for phase in progress_history.old_phases(self.session_dir, later - 1)], ["old", "current"])

    def test_a_phase_that_starts_work_after_the_list_stays_open(self) -> None:
        self.start("old", "current")
        before = after_the_keep_time()
        listed = progress_history.old_phases(self.session_dir, before)
        self.add_event("old", "activity_finished", timestamp_epoch=before + 1)
        self.assertEqual(progress_history.end_old_phases(
            self.session_dir, {phase.instance: "no work" for phase in listed}, before), [])
        self.assertEqual(recorder_state.read_open_phase_ids(self.session_dir), ["old", "current"])


if __name__ == "__main__":
    _ = main()

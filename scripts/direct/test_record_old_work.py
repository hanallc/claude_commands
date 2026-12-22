"""Test the records that the command writes for old work folders."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import final, override
from unittest import mock

from scripts.direct import phase_paths, record_old_work, recorder_state, work_record
from scripts.direct.work_record import WorkKind, WorkRecord
from scripts.lib import session_folder, unit_runs
from scripts.lint import ended_work

START = 1_790_000_000.0
END = START + 60
NOW = START + 90 * ended_work.DAY_SECONDS
FILED = {"L10": START - 5, "L11": START - 5, "L12": START + 7200, "L377": START - 5}


def when(time: float) -> str:
    return datetime.fromtimestamp(time, UTC).isoformat()


@final
class RecordOldWorkTests(unittest.TestCase):
    root: Path = Path()
    events: list[dict[str, object]] = []

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.events = []
        self.enterContext(mock.patch.dict(os.environ, {
            session_folder.ROOT_ENV: str(self.root / "session"), "UNIT_HISTORY_DIR": str(self.root / "history")}))
        _ = self.enterContext(mock.patch.object(record_old_work, "item_times", return_value=record_old_work.ItemTimes(
            FILED, frozenset({"L13"}))))

    def run_folder(self, run: str) -> Path:
        return self.root / "session" / "demo" / run

    def phase(self, phase: str, title: str = "", *, plan: str = "", end: float = END) -> None:
        fields: dict[str, object] = {"schema_version": 1, "phase_id": phase, "phase_title": title, "plan_doc": plan}
        self.events.append({**fields, "event_type": "phase_started", "timestamp_epoch": START})
        if end:
            self.events.append({**fields, "event_type": "phase_finished", "timestamp_epoch": end})

    def record(self, run: Path, *options: str, opened: tuple[str, ...] = (), names: dict[str, str] | None = None) -> list[str]:
        run.mkdir(parents=True, exist_ok=True)
        state = {"run_id": "saved", recorder_state.OPEN_PHASES_KEY: [{"id": phase} for phase in opened],
                 recorder_state.WORK_NAMES_KEY: names or {}}
        _ = (run / unit_runs.STATE_FILE).write_text(json.dumps(state))
        history = recorder_state.run_events_path(run)
        history.parent.mkdir(parents=True, exist_ok=True)
        _ = history.write_text("".join(json.dumps(event) + "\n" for event in self.events))
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as errors:
            code = record_old_work.main([str(run), *options])
        self.assertEqual(code, 0, errors.getvalue())
        return output.getvalue().splitlines()

    def test_each_folder_gets_the_record_that_its_history_proves(self) -> None:
        run = self.run_folder("run/saved")
        phases = run / phase_paths.PHASES_DIR
        self.phase("l10-fix", "Fix it")
        self.phase("part", "List 11: the second part", plan="docs/plan.md")
        self.phase("1383", "1383")
        self.phase("l12", "The item is newer than the work")
        self.phase("i377", "Why the build stops")
        self.phase("i10", "Item 10: why the test stops")
        self.phase("open", end=0)
        self.phase("lost", end=0)
        self.phase("l13")
        self.phase("again")
        self.phase("again", end=0)
        self.phase("prompted")
        expected = {
            "l10-fix": WorkRecord(WorkKind.ITEM, "l10-fix", "L10", when(START), when(END)),
            "part": WorkRecord(WorkKind.PHASE, "part", "L11", when(START), when(END)),
            "1383": WorkRecord(WorkKind.STYLE, "1383", "", when(START), when(END)),
            "l12": WorkRecord(WorkKind.TASK, "l12", "", when(START), when(END)),
            "i377": WorkRecord(WorkKind.TASK, "i377", "", when(START), when(END)),
            "i10": WorkRecord(WorkKind.ITEM, "i10", "L10", when(START), when(END)),
            "open": WorkRecord(WorkKind.TASK, "open", "", when(START)),
            "prompted": WorkRecord(WorkKind.ITEM, "prompted", "L11", when(START), when(END)),
        }
        stays = {"lost": "its phase started, has no end and is not open", "l13": "L13 cannot be read",
                 "notes": "no phase history and no List item"}
        edit = phase_paths.EDIT_WORK_PREFIX + "1a2b"
        for name in (*expected, *stays, "again", "kept", edit):
            (phases / name).mkdir(parents=True)
        _ = (phases / "prompted" / "implementation_prompt.md").write_text("Goal\nList 11\n")
        kept = WorkRecord(WorkKind.TASK, "kept", "", when(START))
        work_record.write(phases / "kept", kept)

        listed = self.record(run, "--dry-run", opened=("open", "again"))
        self.assertEqual([path.parent.name for path in phases.glob("*/work.json")], ["kept"])
        self.assertEqual(self.record(run, opened=("open", "again")), listed)
        for name, record in expected.items():
            with self.subTest(name=name):
                self.assertEqual(work_record.read(phases / name), record)
        # A phase that started again after its end is open.
        self.assertEqual(work_record.read(phases / "again"), WorkRecord(WorkKind.TASK, "again", "", when(START)))
        self.assertEqual(work_record.read(phases / "kept"), kept)
        self.assertFalse((phases / edit / work_record.FILE).exists())
        for name, reason in stays.items():
            self.assertIn(f"{phases / name}  no record: {reason}", listed)
        self.assertEqual(listed[-1], f"{len(expected) + 1} get a record; {len(stays)} have no proof and stay")

        items: dict[str, ended_work.WorkEnd] = {
            "L10": datetime.fromtimestamp(END, UTC), "L11": ended_work.WorkKeepReason.ITEM_OPEN}
        for name, reason in (("l10-fix", None), ("part", ended_work.WorkKeepReason.ITEM_OPEN), ("1383", None),
                             ("open", ended_work.WorkKeepReason.WORK_OPEN)):
            with self.subTest(closed=name):
                self.assertEqual(ended_work.keep_reason(phases / name, items, NOW, ended_work.keep_seconds()), reason)

    def test_a_unit_folder_uses_the_saved_name_of_each_phase(self) -> None:
        run = self.run_folder(session_folder.UNIT)
        self.phase("48", "List 10: the first step")
        folder = run.parent / "L10" / "first"
        folder.mkdir(parents=True)
        _ = self.record(run, names={"48": "L10/first"})
        self.assertEqual(work_record.read(folder), WorkRecord(WorkKind.ITEM, "48", "L10", when(START), when(END)))

    def test_a_merge_order_ended_when_its_last_commit_arrived_on_main(self) -> None:
        repository = self.root / "repository"
        commits: dict[str, str] = {}

        def git(*arguments: str, time: float = START) -> str:
            return subprocess.run(
                ["git", "-C", str(repository), "-c", "user.name=Test", "-c", "user.email=test@example.com", *arguments],
                check=True, capture_output=True, text=True, env={**os.environ, "GIT_COMMITTER_DATE": when(time)}).stdout.strip()

        repository.mkdir()
        _ = git("init", "-q", "-b", "main")
        for name, branch, time in (("base", "", START), ("work", "work", START + 10), ("later", "main", START + 20)):
            if branch:
                _ = git("checkout", "-q", *(("-b",) if branch == "work" else ()), branch)
            _ = git("commit", "-q", "--allow-empty", "-m", name, time=time)
            commits[name] = git("rev-parse", "HEAD")
        _ = git("merge", "-q", "--no-ff", "-m", "merge", "work", time=START + 30)
        _ = git("update-ref", record_old_work.MAIN_REF, "HEAD")
        _ = git("commit", "-q", "--allow-empty", "-m", "not on main")
        commits["waits"] = git("rev-parse", "HEAD")
        arrivals = record_old_work.main_arrivals(repository)
        self.assertEqual([arrivals.get(commits[name]) for name in ("base", "work", "later", "waits")],
                         [START, START + 30, START + 20, None])

        run = self.run_folder("run/saved")
        for name, commit in (("merged", "work"), ("waits", "waits")):
            folder = run / phase_paths.PHASES_DIR / name
            folder.mkdir(parents=True)
            _ = (folder / "prompt.md").write_text(f"Run merge_checkpoint.py for {commits['base']} and {commits[commit]}.\n")
            os.utime(folder / "prompt.md", (START, START))
        with mock.patch.object(record_old_work, "_all_arrivals", return_value=arrivals):
            listed = self.record(run)
        self.assertEqual(work_record.read(run / phase_paths.PHASES_DIR / "merged"),
                         WorkRecord(WorkKind.MERGE, "merged", "", when(START), when(START + 30)))
        self.assertIn("a merge order with no proof that each commit is on main", listed[1])


if __name__ == "__main__":
    _ = unittest.main()

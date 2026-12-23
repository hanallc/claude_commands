"""Tests for each unit's staff name, phase and task."""
from __future__ import annotations
from scripts.lint.memory_test_support import copy_config_fixture

from scripts.lint.memory_test_support import write_config_fixture

from scripts.agents import detached_runs, remote, restart

import contextlib
import io
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from dataclasses import replace
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from zoneinfo import ZoneInfo
from types import SimpleNamespace
from typing import BinaryIO, NamedTuple, TextIO, cast, override
from unittest.mock import ANY, Mock, call, patch


from scripts.production import census, display_cells, land_queue, land_runs, live_units, unit_queue
from scripts.accounts import session_state
from scripts.lib import conf, unit_runs
from scripts.lib.git_test_support import commit_repository, write_fixture_git_config
from scripts.message import send as message_send
from scripts.production import showrunners
from scripts.production import unit_lookup
from scripts.production import session_staff, unit_config
from scripts.production import checkpoint_store, stranded_checkpoints
from scripts.production import waits_on
from scripts.astra import astra_work
from scripts.herdr import herdr, worker_panes
from scripts.herdr.herdr import HerdrPlace
from scripts.production import unit_phases, worker_capacity
from scripts.production.production_doc import read_production
from scripts.production import style_units
from scripts.style import style_ledger
from scripts.style.ledger_test_support import write_style_units
from scripts.production import staff
from scripts.production.staff_test_support import isolated_staff_file, fixture_member, fixture_runtime_id, private_publication_peer, recorded_unit

from scripts.direct import pass_record as pass_recorder
from scripts.direct import phase_table
from scripts.direct import plan_history, progress_history, recorder_state
from scripts.direct.findings_test_support import invoke_findings
from scripts.direct.recorder_fixture import invoke_recorder


def unit(name: str, claude: unit_lookup.Claude | None, *, activity: str = "") -> live_units.LiveUnit:
    member = next((row for row in staff.snapshot().rows if row.kind == "unit" and row.name == name),
                  session_state.UnrecordedStaff())
    if isinstance(claude, unit_lookup.LiveClaude):
        if isinstance(member, staff.StaffRow):
            claude = claude._replace(session_id=member.current_session)
        if activity:
            claude = claude._replace(activity=activity)
    observed_activity = (session_state.LiveActivity(claude.activity) if isinstance(claude, unit_lookup.LiveClaude)
                         else session_state.NoLiveSession())
    observed = unit_lookup.LabeledSession(name, claude, HerdrPlace(f"label-of-{name}", "w1:p1")) if claude is not None else None
    machine = member.worktree.machine if isinstance(member, staff.StaffRow) and isinstance(member.worktree, staff.PresentWorktree) else ""
    owner = session_staff.checked_unit_owner(observed)
    return live_units.LiveUnit(name, observed, status=session_state.classify(member, observed_activity), member=member,
                               machine=machine, owner=owner, lifecycle=session_state.staff_state(member))


def live(name: str) -> unit_lookup.LiveClaude:
    return unit_lookup.LiveClaude(name, f"{name}-id", f"/run/{name}.sock", 1)


def typed_record(plan: Path, *statuses: str) -> phase_table.PhaseRecord:
    now = datetime(2026, 10, 16, 18, tzinfo=UTC)
    rows: list[phase_table.DonePhase | phase_table.OpenPhase | phase_table.TodoPhase] = []
    current: phase_table.OpenPhase | phase_table.NoOpenPhase = phase_table.NoOpenPhase()
    for index, status in enumerate(statuses, 1):
        if status == "done":
            rows.append(phase_table.DonePhase(str(index), f"Delivery {index}", phase_table.PhaseTimingNotRecorded()))
        elif status == "running":
            current = phase_table.OpenPhase(str(index), f"Delivery {index}", now,
                phase_table.PhaseProgressNotReported(), phase_table.EtaUnavailable(),
                phase_table.EtaNeverStated(), f"instance-{index}")
            rows.append(current)
        else:
            rows.append(phase_table.TodoPhase(str(index), f"Delivery {index}", phase_table.PhaseTimingNotPredicted()))
    return phase_table.PhaseRecord(plan, now, current, rows, phase_table.UnknownFinish())


LOCAL = census.Census((census.CensusMachine("natedev", census.CensusMachineReachability.REACHED),), (), ())


def session_of(member: staff.StaffRow, status: str | None) -> census.CensusSession:
    return census.CensusSession(member.current_session, status)


def census_worker(name: str, parent: staff.StaffId, *, status: str | None = "busy", activity: str | None = None,
                  phase: str = "", runs: Sequence[census.CensusRun] = ()) -> census.CensusWorker:
    assignment = census.CensusPass("impl", phase) if phase else census.NoPass()
    return census.CensusWorker(staff.StaffId(f"{name}-id"), name, parent, status, activity, assignment, tuple(runs))


def tiles(*, sessions: Sequence[census.CensusSession] = (),
          workers: Sequence[census.CensusWorker] = ()) -> census.Census:
    return LOCAL._replace(sessions=tuple(sessions), workers=tuple(workers))


def table_of(units: list[live_units.LiveUnit], records: dict[str, object], repository: Path) -> str:
    return unit_phases.table(units, records, columns=1000, census_read=LOCAL, repository=repository)


class DetailRow(NamedTuple):
    """One item, work name, and state from the unit's table."""

    item: str
    work: str
    state: str


def detail_rows(rendered: str, name: str) -> list[DetailRow]:
    """Read one unit's table and join its continued cells."""
    rows: list[DetailRow] = []
    selected = False
    for line in rendered.splitlines():
        if line.startswith("**"):
            if selected:
                break
            selected = line.startswith(f"**{name}**")
        if not selected or not line.startswith("| "):
            continue
        cells = [cell.strip().replace("\\|", "|") for cell in re.split(r"(?<!\\)\|", line)[1:-1]]
        if cells in (["Item", "Work", "State"], ["---", "---", "---"]):
            continue
        if len(cells) != 3:
            raise AssertionError(f"Expected three cells: {line}")
        item, work, state = cells
        if rows and rows[-1][0] == item and (not work or not state):
            previous = rows.pop()
            rows.append(DetailRow(item, " ".join(filter(None, (previous.work, work))),
                                  " ".join(filter(None, (previous.state, state)))))
        else:
            rows.append(DetailRow(item, work, state))
    return rows


class UnitPhasesTests(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(patch.object(unit_runs, "RUN_ROOT", self.root / "runs"))
        config = self.root / "table-conf"
        _ = cast(object, copy_config_fixture(Path(__file__).resolve().parents[2] / 'config', config))
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(config)})))
        _ = self.enterContext(patch("socket.gethostname", return_value="natedev"))
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        _ = self.enterContext(private_publication_peer(self.root))
        from scripts.message import process_table
        sessions = self.root / "sessions"
        sessions.mkdir()
        self.enterContext(patch.dict(os.environ, {"NOTIFIER_SESSIONS_DIR": str(sessions),
                                                    "STALL_WATCH_STATE_DIR": str(self.root / "stall-watch"),
                                                    "UNIT_HISTORY_DIR": str(self.root / "history"),
                                                    "UNIT_QUEUE_STATE_DIR": str(self.root / "queue"),
                                                    "XDG_STATE_HOME": str(self.root / "state"),
                                                    "GATE_STATE_DIR": str(self.root / "merge-gate")}))
        _ = self.enterContext(patch.object(process_table, "snapshot", return_value={}))
        _ = self.enterContext(patch.object(census, "read", return_value=LOCAL))

    def test_unit_count_cache_filters_sources_and_retries_failed_reads(self) -> None:
        from scripts.statusline import counts_row
        from scripts.production import session_staff

        doc = self.root / "production.md"
        ledger = self.root / "efficiency.md"
        _ = doc.write_text("# Production\n\n> **Status: PRODUCTION — running**\n"
                           + f"- **Efficiency ledger:** {ledger}\n")
        owner = fixture_member("showrunner", name="cache-owner", doc=staff.LiveDoc("natedev", doc))
        member = fixture_member("unit", name="cache-unit", parent=owner.id)
        _ = ledger.write_text(f"- 2026-11-12 config: Own [by: {member.id}] — proposed\n"
                              + f"- 2026-11-12 config: Other [by: {owner.id}] — proposed\n")
        notifier = self.root / "notifier"
        instance = notifier / f"showrunner-{owner.id}"
        instance.mkdir(parents=True)
        _ = (instance / "conf").write_text(
            f"TARGET=session:{owner.current_session}\nCHECK=zsh /x/production_check.sh {owner.id}\n")
        _ = (self.root / "table-conf/statusline.conf").write_text("# whole: 1..\ncounts.retry_seconds=7\n")
        environment = {"HOME": str(self.root), "NOTIFIER_STATE_DIR": str(notifier),
                       "SHOWRUNNER_STATE_DIR": str(self.root / "state"),
                       "USER_ZONE": "",
                       "CHANGE_REVIEW_DIR": str(self.root), "REVIEW_LINKS_ROOT": str(self.root / "links")}
        open_path = Path.open

        def open_source(path: Path, mode: str = "r", buffering: int = -1, encoding: str | None = None,
                        errors: str | None = None, newline: str | None = None) -> TextIO | BinaryIO:
            if path == ledger:
                raise PermissionError(str(path))
            return cast(TextIO | BinaryIO, open_path(path, mode, buffering, encoding, errors, newline))

        with (patch.dict(os.environ, environment),
              patch.object(session_staff, "member_sources", return_value=session_staff.MemberSources(()))):
            cache = counts_row.write_unit(member.id)
            self.assertEqual(cache.read_text().splitlines()[:2], ["Review: 1 efficiency", ""])
            self.assertIn(str(self.root / "table-conf/user_zone.conf"), cache.read_text().splitlines()[2:])
            with patch.object(Path, "open", open_source), patch.object(time, "time", return_value=1000):
                cache = counts_row.write_unit(member.id)
            line, due, *sources = cache.read_text().splitlines()
            self.assertEqual((line, due), ("", "1007"))
            self.assertIn(str(ledger), sources)
            self.assertIn(str(doc), sources)
            self.assertIn(f"source=unit:{member.id}", sources)
            cache = counts_row.write_unit(member.id)
            self.assertEqual(cache.read_text().splitlines()[:2], ["Review: 1 efficiency", ""])

    def member(self, name: str) -> staff.StaffRow:
        owner = fixture_member("showrunner", name="sdlc")
        occupied = any(isinstance(row.worktree, staff.PresentWorktree) and row.worktree.path == self.root
                       for row in staff.snapshot().rows)
        tree = self.root / name if occupied else self.root
        tree.mkdir(exist_ok=True)
        return fixture_member("unit", name=name, parent=owner.id,
            worktree=staff.PresentWorktree("natedev", tree))

    def write_run(self, member: staff.StaffRow, name: str, phases: Sequence[tuple[str, str]],
                  tail: Sequence[dict[str, object]] = (), *, started: float = 100,
                  plan: str = "") -> Path:
        history = self.root / "history/runs"
        history.mkdir(parents=True, exist_ok=True)
        folder = self.root / "runs" / name
        folder.mkdir(parents=True, exist_ok=True)
        header: dict[str, object] = {"event_type": "run_started", "run_id": name,
            "owner_staff_id": member.id, "owner_session": member.current_session,
            "working_dir": str(self.root), "plan_doc": plan, "run_started_at": started}
        events = [header, *({"event_type": "phase_started", "phase_id": phase,
            "phase_title": title, "phase_instance_id": phase + "-instance",
            "phase_started_at": started + index + 1, "timestamp_epoch": started + index + 1}
            for index, (phase, title) in enumerate(phases)), *tail]
        opened: dict[str, dict[str, object]] = {}
        for event in events:
            instance = event.get("phase_instance_id")
            if not isinstance(instance, str):
                continue
            if event.get("event_type") == "phase_started":
                opened[instance] = {"id": event.get("phase_id"), "instance_id": instance, "status": "active"}
            elif event.get("event_type") == "phase_finished":
                _ = opened.pop(instance, None)
        _ = (folder / unit_runs.STATE_FILE).write_text(json.dumps({**header, "open_phases": list(opened.values())}))
        path = history / (name + ".jsonl")
        _ = path.write_text("".join(json.dumps(row) + "\n" for row in events))
        _ = staff.set_run(member.id, staff.OpenRun(folder))
        return path

    def phase_event(self, kind: str, phase: str, **fields: object) -> dict[str, object]:
        return {"event_type": kind, "phase_id": phase, "phase_instance_id": phase + "-instance", **fields}

    def queue(self, member: staff.StaffRow, *items: unit_queue.QueuedItem) -> Path:
        path = unit_queue.state_path(member.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(json.dumps([unit_queue.stored(item) for item in items]))
        return path

    def blocks(self, members: Sequence[staff.StaffRow], records: dict[str, object], *,
               workers: Sequence[census.CensusWorker] = (), statuses: Sequence[str] = (), columns: int = 1000,
               census_failure: census.CensusFailed | None = None) -> str:
        units = [unit(row.name, live(row.name), activity=statuses[index] if statuses else "")
                 for index, row in enumerate(members)]
        return unit_phases.table(units, records, repository=self.root,
            now=datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp(), zone=ZoneInfo("UTC"),
            columns=columns,
            census_read=census_failure or tiles(workers=workers))

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def repository(self) -> str:
        self.enterContext(patch.dict(os.environ, {
            "GIT_CONFIG_GLOBAL": str(write_fixture_git_config(self.root)), "GIT_CONFIG_NOSYSTEM": "1"}))
        _ = self.git("init", "-q", "-b", "main")
        base = commit_repository(self.root, "Base", allow_empty=True)
        _ = self.git("update-ref", "refs/remotes/origin/main", base)
        return base

    def test_unit_name_comes_from_staff_for_every_session_state(self) -> None:
        member = self.member("namecheck")
        for session in (None, live("another-session"), unit_lookup.ClaudeNotRunning(),
                        unit_lookup.ClaudeUnknown("no records")):
            with self.subTest(session=session):
                rendered = table_of([unit(member.name, session)], {}, self.root)
                status = "unknown" if isinstance(session, unit_lookup.LiveClaude | unit_lookup.ClaudeUnknown) else "exited"
                unknown_owner = isinstance(session, unit_lookup.ClaudeUnknown)
                count = "idle 0 · unknown 1" if unknown_owner else "idle 1"
                heading = "unknown" if unknown_owner else "idle"
                detail = (["| Now | Not recorded | Director's current step not recorded |",
                           "| Next | Not recorded | The director has not chosen the next task |"]
                          if unknown_owner else ["| Now | Nothing to do | No plan or queued work |"])
                self.assertEqual(rendered.splitlines(), [
                    f"working 0 · waiting to merge 0 · waiting on other work 0 · {count} · 1 units", "",
                    "| Unit | Director |", "| --- | --- |", f"| namecheck | {status} |", "",
                    f"**namecheck** — {heading}", "",
                    "| Item | Work | State |", "| --- | --- | --- |", *detail])

    def test_empty_units_are_idle_for_busy_and_idle_directors_without_a_next_row(self) -> None:
        member = self.member("empty")
        path = self.write_run(member, "empty", [])
        cases: tuple[tuple[object, str], ...] = ((None, "No plan or queued work"),
            ({"phases": []}, "No plan or queued work"),
            (typed_record(self.root / "plan.md", "done"), "The plan is complete and the queue is empty"))
        for status in ("busy", "idle"):
            for record, expected in cases:
                with self.subTest(status=status, record=record):
                    with (patch.object(plan_history, "read_run_history", wraps=plan_history.read_run_history) as reads,
                          patch.object(unit_queue, "read_items", wraps=unit_queue.read_items) as queues):
                        rendered = self.blocks([member], {member.name: record}, statuses=[status])
                    self.assertIn("**empty** — idle", rendered)
                    self.assertEqual(detail_rows(rendered, member.name), [DetailRow("Now", "Nothing to do", expected)])
                    self.assertEqual(rendered.splitlines()[0],
                        "working 0 · waiting to merge 0 · waiting on other work 0 · idle 1 · 1 units")
                    self.assertEqual([call.args[0] for call in reads.call_args_list], [path])
                    self.assertEqual(queues.call_count, 1)

    def test_finished_steps_of_closed_phases_do_not_supply_now(self) -> None:
        member = self.member("closed")
        at = datetime(2026, 11, 15, 17, 57, tzinfo=UTC).timestamp()
        for kind in ("pass", "activity"):
            for queued in (False, True):
                with self.subTest(kind=kind, queued=queued):
                    _ = self.write_run(member, "closed", [("closed", "Closed delivery")], [
                        self.phase_event(kind + "_started", "closed", pass_kind="impl", pass_instance_id="writer",
                                         activity_instance_id="check", activity_text="Checks the closed delivery"),
                        self.phase_event(kind + "_finished", "closed", pass_kind="impl", pass_instance_id="writer",
                                         activity_instance_id="check", activity_text="Checks the closed delivery", timestamp_epoch=at),
                        self.phase_event("phase_finished", "closed", status="completed")])
                    _ = self.queue(member, *([unit_queue.QueuedItem("Next delivery")] if queued else []))
                    rendered = self.blocks([member], {}, statuses=["busy"])
                    rows = detail_rows(rendered, member.name)
                    if queued:
                        self.assertIn(("Now", "Not recorded", "Director's current step not recorded"), rows)
                        self.assertIn(("Next", "Next delivery", "Ready"), rows)
                    else:
                        self.assertEqual(rows, [DetailRow("Now", "Nothing to do", "No plan or queued work")])
                    self.assertNotIn("finished at", rendered)

    def test_top_table_names_the_director_and_keeps_its_status_values(self) -> None:
        member = self.member("director")
        _ = self.write_run(member, "director", [("work", "Check delivery")], [
            self.phase_event("activity_started", "work", activity_text="checks delivery")])
        for status, expected in (("", "unknown"), ("idle", "idle"), ("busy", "busy")):
            with self.subTest(status=status):
                rendered = self.blocks([member], {}, statuses=[status])
                self.assertIn("| Unit | Director |", rendered)
                self.assertIn(f"| director | {expected} |", rendered)
                self.assertIn("**director** — working", rendered)
                self.assertNotIn("| Status |", rendered)

    def test_census_failure_preserves_checked_director_activity(self) -> None:
        member = self.member("director")
        for status in ("idle", "busy"):
            with self.subTest(status=status):
                rendered = self.blocks([member], {}, statuses=[status],
                                       census_failure=census.CensusFailed("census unavailable"))
                self.assertIn(f"| director | {status} |", rendered)

    def test_narrow_director_column_keeps_the_recorded_status_word(self) -> None:
        for title in ("Director", "Status"):
            with self.subTest(title=title):
                _, rows = display_cells.wrapped(
                    ("Unit", title, "Progress", "Phase", "ETA Next", "ETA Plan"),
                    [("admin-console", "unreadable", "🟩" * 20, "restart-record-replace", "23:55", "23:55")], 40)
                self.assertTrue(rows)
                self.assertEqual([row[1] for row in rows if row[1]], ["unreadable"])

    def test_blocks_keep_full_text_at_each_width(self) -> None:
        member = self.member("wide")
        title = "Review 界面 | delivery " + "é" * 180
        queued = "Read the complete report " + "long_identifier_" * 20
        _ = self.write_run(member, "wide", [("review", title)], [
            self.phase_event("activity_started", "review", activity_instance_id="activity",
                             activity_text="checks " + "all details " * 30)])
        _ = self.queue(member, unit_queue.QueuedItem(queued))
        for columns in (40, 80, 120, 180):
            with self.subTest(columns=columns), patch.dict(os.environ, {"COLUMNS": str(columns)}):
                rendered = self.blocks([member], {}, columns=columns)
                blocks = rendered[rendered.index("**wide**"):]
                rows = detail_rows(rendered, "wide")
                self.assertEqual([(row.item, "".join(row.work.split())) for row in rows],
                                 [("Now", "".join((title + " (review)").split())),
                                  ("Next", "".join(queued.split()))])
                self.assertEqual(" ".join(rows[0][2].split()),
                                 "Director checks " + ("all details " * 30).strip())
                self.assertIn("\\|", blocks)
                self.assertEqual(rendered.count("**wide**"), 1)
                self.assertEqual(rendered.count("| Unit |"), 1)
                self.assertIn("**wide** — working\n\n| Item | Work | State |\n", blocks)
                self.assertGreater(sum(line.startswith("| Now |") for line in blocks.splitlines()), 1)
                self.assertTrue(any(line.startswith("| Now |  | ") for line in blocks.splitlines()))
                for text in ("in work", "merged today", "fix rounds", "Non-Phase Work", "nothing open",
                             "Workers |", "…"):
                    self.assertNotIn(text, rendered)

    def test_blocks_sort_units_and_show_machines_only_when_needed(self) -> None:
        members = [self.member(name) for name in ("zulu", "Beta", "alpha")]
        selected = [unit(row.name, live(row.name)) for row in members]
        selected[1] = selected[1]._replace(machine="mac")
        rendered = unit_phases.table(selected, {}, repository=self.root, census_read=LOCAL)
        self.assertEqual([line for line in rendered.splitlines() if line.startswith("**")],
                         ["**alpha** (natedev) — idle", "**Beta** (mac) — idle", "**zulu** (natedev) — idle"])
        self.assertEqual(rendered.count("\n\n"), 7)
        self.assertEqual(rendered.count("| Item | Work | State |"), 3)
        self.assertEqual(rendered.count("| Now |"), 3)
        self.assertEqual(rendered.count("| Now | Nothing to do | No plan or queued work |"), 3)
        self.assertNotIn("| Next |", rendered)
        for field in ("Also", "Wait", "Merge"):
            self.assertNotIn(f"| {field} |", rendered)
        self.assertEqual(unit_phases.table([], {}, repository=self.root, census_read=LOCAL).strip(),
                         "working 0 · waiting to merge 0 · waiting on other work 0 · idle 0 · 0 units")

    def test_old_recorder_state_refuses_each_entry_point_before_writing(self) -> None:
        doc = self.root / "production.md"
        _ = doc.write_text("# Production\n- **Merge branch:** main\n")
        owner = fixture_member("showrunner", name="shape-owner", doc=staff.LiveDoc("natedev", doc))
        member = fixture_member("unit", name="shape", parent=owner.id,
                                worktree=staff.PresentWorktree("natedev", self.root))
        worker = fixture_member("worker", name="shape-worker", parent=member.id,
                                backend=staff.CodexBackend(self.root / "codex"))
        history = self.write_run(member, "shape-run", [("visible", "Visible work")])
        run = self.root / "runs" / history.stem
        state = run / unit_runs.STATE_FILE
        (run / ".progress_history.lock").touch()
        converted = cast(dict[str, object], json.loads(state.read_bytes()))
        converted["history_file"] = str(history)
        passed = {"worker_id": worker.id, "instance_id": "visible-pass", "status": "active"}
        converted["pass"] = {worker.name: passed}
        old = {
            **converted,
            "phase_last_percent": None,
            "phase": {"id": "legacy", "instance_id": "legacy-instance", "status": "active"},
        }
        refusal = (f"Recorder state {state} has the old shape from before the 11-19 conversion and cannot be read. "
                   + "No converter remains.\n")
        environment = {**os.environ, "HOME": str(self.root), "UNIT_NOW_EPOCH": "200",
                       "PHASE_TABLE_VAULT": str(self.root / "absent-vault")}
        session_args = ["--session-dir", str(run)]

        def progress(*args: str) -> subprocess.CompletedProcess[str]:
            return invoke_recorder([*args, *session_args], environment, self.root)

        # The checkpoint lookup only reads events of the current schema.
        events = [cast(dict[str, object], json.loads(line)) for line in history.read_text().splitlines()]
        for event in events:
            event.update(schema_version=progress_history.SCHEMA_VERSION, run_id=run.name, working_dir=str(self.root))
        _ = history.write_text("".join(json.dumps(event) + "\n" for event in events))
        _ = state.write_text(json.dumps(converted))
        commit = self.repository()
        checkpoint = progress("checkpoint", "--commit", commit, "--phase-id", "visible")
        self.assertEqual(checkpoint.returncode, 0, checkpoint.stderr)
        history_before = history.read_bytes()

        def start_checkpoint_wait() -> subprocess.CompletedProcess[str]:
            return invoke_recorder(["start-checkpoint-wait", "--commit", commit, "--working-dir", str(self.root),
                                    "--phase-id", "visible", "--owner-session", "receiver"], environment, self.root)

        seed = start_checkpoint_wait()
        self.assertEqual(seed.returncode, 0, seed.stderr)
        wait_id = seed.stdout.strip()
        wait_log = self.root / "history/wait_attribution.jsonl"
        wait_before = wait_log.read_bytes()
        self.assertIn(b'"state":"CheckpointPhase"', wait_before)
        wait_log.with_suffix(".lock").unlink()

        def finish_external_wait() -> subprocess.CompletedProcess[str]:
            return invoke_recorder(["finish-external-wait", "--wait-id", wait_id], environment, self.root)

        def board() -> subprocess.CompletedProcess[str]:
            output, errors = io.StringIO(), io.StringIO()
            arguments = ["--production", owner.name]
            listing = live_units.UnitListing([unit(member.name, live(member.name))], ())
            with (patch.object(live_units, "read_units", return_value=listing),
                  patch.object(unit_phases, "send_anomalies"),
                  contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors)):
                code = unit_phases.main(arguments, columns=1000)
            return subprocess.CompletedProcess(arguments, code, output.getvalue(), errors.getvalue())

        def astra_brief() -> subprocess.CompletedProcess[str]:
            output, errors = io.StringIO(), io.StringIO()
            arguments = ["brief", "--run-directory", str(run), "--phase", "visible",
                         "--member", worker.name, "--document", str(doc), "--round", "1",
                         "--text-file", str(doc)]
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                code = astra_work.main(arguments)
            return subprocess.CompletedProcess(arguments, code, output.getvalue(), errors.getvalue())

        def herdr_pass() -> subprocess.CompletedProcess[str]:
            try:
                actual = worker_panes.worker_pass(worker, run, record=staff.snapshot())
            except recorder_state.OldRecorderState as error:
                return subprocess.CompletedProcess([], 1, "", f"{error}\n")
            self.assertEqual(actual, passed)
            return subprocess.CompletedProcess([], 0, "", "")

        def capacity_stop() -> subprocess.CompletedProcess[str]:
            from scripts.whoami import quota_state

            faults = fixture_member("showrunner", name="fixture-faults")
            _ = staff.move_duty(staff.Duty.SHOWRUNNER_FAULTS, faults.id)
            output, errors = io.StringIO(), io.StringIO()
            opened = worker_panes.OpenWorker(worker, "pane-1", "terminal-1", herdr.AgentStatus.WORKING)
            closed = worker_panes.ClosedWorker(worker)
            arguments = ["stop"]
            with (patch.object(quota_state, "no_worker_mode", return_value=True),
                  patch.object(session_staff, "pane_parents", return_value=[member]),
                  patch.object(worker_panes, "observe_parents", return_value={member.id: [opened]}),
                  patch.object(worker_panes, "observe", side_effect=[[opened], [closed]]) as observed,
                  patch.object(worker_panes, "observe_worker", return_value=closed),
                  patch.object(worker_panes, "close", return_value=worker_panes.Closed()),
                  patch.object(worker_panes, "parent_run_index", return_value={member.current_session: [str(run)]}),
                  patch.object(herdr, "Herdr"), patch.object(herdr, "shared_session", return_value="fixture"),
                  patch.object(restart, "stop_row", return_value=True) as stop_row,
                  patch.object(detached_runs, "live_runs_for_staff", return_value=[]),
                  patch.object(worker_panes, "forget_restart"),
                  patch.object(message_send, "send", return_value=message_send.Result("sent", "fixture")),
                  patch.object(worker_capacity, "_send", return_value=True) as send,
                  contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors)):
                code = worker_capacity.main(arguments)
            if code == 1:
                stop_row.assert_not_called()
                self.assertEqual(observed.call_count, 1)
                self.assertEqual(send.call_args_list, [call(member.id, ANY), call(f"staff:{faults.id}", ANY)])
                self.assertIn(refusal.strip(), str(send.call_args_list))
            else:
                stop_row.assert_called_once_with(worker, ANY, deadline=ANY)
                self.assertEqual(worker_panes.worker_pass(worker, run, record=staff.snapshot()).get("status"),
                                 "canceled")
            return subprocess.CompletedProcess(arguments, code, output.getvalue(), errors.getvalue())

        commands: tuple[tuple[str, Callable[[], subprocess.CompletedProcess[str]]], ...] = (
            ("progress", lambda: progress("progress", "--all")),
            ("findings", lambda: invoke_findings(["status", *session_args], environment, self.root)),
            ("units board", board),
            ("start checkpoint wait", start_checkpoint_wait),
            ("finish external wait", finish_external_wait),
            ("finish-phase", lambda: progress("finish-phase", "--phase-id", "visible", "--status", "stopped")),
            ("Herdr worker pass", herdr_pass),
            ("Astra brief", astra_brief),
            ("capacity stop", capacity_stop),
        )
        for name, command in commands:
            with self.subTest(entry=name):
                old_bytes = (json.dumps(old) + "\n").encode()
                _ = state.write_bytes(old_bytes)
                result = command()
                if name == "capacity stop":
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(refusal.strip(), result.stderr)
                else:
                    self.assertEqual((result.returncode, result.stdout, result.stderr), (1, "", refusal))
                self.assertEqual(state.read_bytes(), old_bytes)
                self.assertEqual(history.read_bytes(), history_before)
                self.assertFalse((self.root / "history/wait_attribution.lock").exists())
                self.assertEqual(wait_log.read_bytes(), wait_before)
                self.assertFalse((run / "design").exists())
        for name, command in commands:
            with self.subTest(entry=name, shape="converted"):
                _ = state.write_text(json.dumps(converted))
                accepted = command()
                self.assertEqual(accepted.returncode, 0, accepted.stderr)

    def test_recorder_writers_refuse_old_state_before_creating_a_lock(self) -> None:
        member = self.member("shape")
        writers: tuple[tuple[str, Callable[[Path], object]], ...] = (
            ("set unit", lambda run: progress_history.set_unit(run, "sdlc", member.name)),
            ("begin dispatch", lambda run: progress_history.begin_dispatch(run, slot="impl", phase="visible",
                role="impl", worker_name="impl", worker_id=staff.StaffId("worker"), launcher_command=[],
                prompt=self.root / "prompt.md", kind="impl", lens="")),
            ("record turn wait", lambda run: progress_history.record_turn_wait(run, member.current_session,
                                                                              "decision: choose the next phase")),
        )
        for name, write in writers:
            with self.subTest(writer=name):
                history = self.write_run(member, name.replace(" ", "-"), [("visible", "Visible work")])
                run = self.root / "runs" / history.stem
                state = run / unit_runs.STATE_FILE
                old = cast(dict[str, object], json.loads(state.read_bytes()))
                old.update(phase_last_percent=None, history_file=str(history))
                old_bytes = json.dumps(old).encode()
                _ = state.write_bytes(old_bytes)
                history_before = history.read_bytes()
                lock = run / ".progress_history.lock"
                self.assertFalse(lock.exists())
                with self.assertRaisesRegex(recorder_state.OldRecorderState, "has the old shape"):
                    _ = write(run)
                self.assertFalse(lock.exists())
                self.assertEqual(state.read_bytes(), old_bytes)
                self.assertEqual(history.read_bytes(), history_before)

    def test_phase_names_the_open_phase_or_where_the_plan_stands(self) -> None:
        member = self.member("plan")
        cases: list[tuple[object, str, DetailRow, DetailRow | None, tuple[tuple[str, str], ...], unit_phases.PlanSource]] = [
            (typed_record(self.root / "plan.md", "done", "todo", "todo"), "unknown",
             DetailRow("Now", "Not recorded", "Director's current step not recorded"),
             DetailRow("Next", "Delivery 2 (2)", "Not started"), (), unit_phases.PlanSource.READABLE),
            (typed_record(self.root / "plan.md", "done"), "idle",
             DetailRow("Now", "Nothing to do", "The plan is complete and the queue is empty"),
             None, (), unit_phases.PlanSource.READABLE),
            ({"current": None, "phases": []}, "idle",
             DetailRow("Now", "Nothing to do", "No plan or queued work"), None, (), unit_phases.PlanSource.EMPTY),
            (None, "idle", DetailRow("Now", "Nothing to do", "No plan or queued work"),
             None, (), unit_phases.PlanSource.ABSENT),
            ({"unavailable": "plan unreadable"}, "unknown",
             DetailRow("Now", "Not recorded", "Director's current step not recorded"),
             DetailRow("Next", "Not recorded", "The director has not chosen the next task"), (), unit_phases.PlanSource.UNAVAILABLE),
            (None, "unknown", DetailRow("Now", "Current work (extra)", "Director's current step not recorded"),
             DetailRow("Next", "Not recorded", "The director has not chosen the next task"),
             (("extra", "Current work"),), unit_phases.PlanSource.ABSENT),
        ]
        original_facts = unit_phases.task_facts
        for record, bucket, now, next_text, phases, source in cases:
            with self.subTest(record=record, phases=phases):
                seen: list[unit_phases.UnitTaskFacts] = []

                def facts(selected: object, events: Sequence[dict[str, object]]) -> unit_phases.UnitTaskFacts:
                    found = original_facts(selected, events)
                    seen.append(found)
                    return found

                _ = self.write_run(member, "plan", phases)
                with patch.object(unit_phases, "task_facts", side_effect=facts):
                    rendered = self.blocks([member], {member.name: record})
                self.assertIn(f"**plan** — {bucket}", rendered)
                rows = detail_rows(rendered, "plan")
                self.assertIn(now, rows)
                if next_text is None:
                    self.assertEqual(rows, [now])
                else:
                    self.assertIn(next_text, rows)
                self.assertEqual(len(seen), 1)
                self.assertEqual(seen[0].plan_source, source)
                if isinstance(record, phase_table.PhaseRecord) and len(record.phases) == 3:
                    self.assertIn(("Later", "Delivery 3 (3)", "Not started"), rows)
                if source != unit_phases.PlanSource.READABLE:
                    self.assertNotIn("Nothing queued", rendered)

    def test_configured_missing_plans_are_absent_only_in_existing_local_worktrees(self) -> None:
        owner = fixture_member("showrunner", name="sdlc")
        config = unit_config.UnitConfig(unit_config.PlanFile(Path("docs/plan.md")), unit_config.NoAppPort(), ())
        cases: tuple[tuple[str, str, bool, OSError | UnicodeError], ...] = (
            ("removed", "natedev", True, FileNotFoundError("plan removed")),
            ("missing-tree", "natedev", False, FileNotFoundError("worktree missing")),
            ("remote-tree", "mac", True, FileNotFoundError("remote plan unreadable here")),
            ("permission", "natedev", True, PermissionError("plan denied")),
            ("read-error", "natedev", True, OSError("plan read failed")),
            ("encoding", "natedev", True, UnicodeError("plan encoding failed")),
        )
        for name, machine, exists, error in cases:
            with self.subTest(name=name):
                tree = self.root / name
                if exists:
                    tree.mkdir()
                member = fixture_member("unit", name=name, parent=owner.id,
                    worktree=staff.PresentWorktree(machine, tree))
                with (patch.object(unit_lookup, "doc_units", return_value=[member]),
                      patch.object(session_staff.RowResolver, "unit_config", return_value=config),
                      patch.object(plan_history, "plan_phases", side_effect=error) as read):
                    records = unit_phases.production_records(self.root / "production.md")
                read.assert_called_once_with(tree / "docs/plan.md")
                absent = name == "removed"
                self.assertEqual(unit_phases.task_facts(records[name], ()).plan_source,
                                 unit_phases.PlanSource.ABSENT if absent else unit_phases.PlanSource.UNAVAILABLE)
                rendered = self.blocks([member], records, statuses=["busy"])
                label = f" ({machine})" if machine != "natedev" else ""
                self.assertIn(f"**{name}**{label} — {'idle' if absent else 'unknown'}", rendered)
                if absent:
                    self.assertEqual(detail_rows(rendered, name),
                        [DetailRow("Now", "Nothing to do", "No plan or queued work")])
                else:
                    self.assertNotIn("Nothing to do", rendered)
                    self.assertIn("unavailable", unit_phases.record_fields(records[name]))

    def test_fallback_missing_plans_are_absent_only_in_existing_local_worktrees(self) -> None:
        owner = fixture_member("showrunner", name="sdlc")
        original_facts = unit_phases.task_facts
        cases: tuple[tuple[str, str, bool, OSError | UnicodeError], ...] = (
            ("removed", "natedev", True, FileNotFoundError("plan removed")),
            ("missing-tree", "natedev", False, FileNotFoundError("worktree missing")),
            ("remote-tree", "mac", True, FileNotFoundError("remote plan unreadable here")),
            ("permission", "natedev", True, PermissionError("plan denied")),
            ("read-error", "natedev", True, OSError("plan read failed")),
            ("encoding", "natedev", True, UnicodeError("plan encoding failed")),
        )
        for name, machine, exists, error in cases:
            with self.subTest(name=name):
                tree = self.root / name
                if exists:
                    tree.mkdir()
                member = fixture_member("unit", name=name, parent=owner.id,
                    worktree=staff.PresentWorktree(machine, tree))
                _ = self.write_run(member, name, (), plan="docs/plan.md")
                sources: list[unit_phases.PlanSource] = []

                def facts(record: object, events: Sequence[dict[str, object]]) -> unit_phases.UnitTaskFacts:
                    found = original_facts(record, events)
                    sources.append(found.plan_source)
                    return found

                with (patch.object(plan_history, "plan_phases", side_effect=error) as read,
                      patch.object(unit_phases, "task_facts", side_effect=facts)):
                    rendered = self.blocks([member], {name: {"unavailable": "configured plan unavailable"}},
                                           statuses=["busy"])
                read.assert_called_once_with(tree / "docs/plan.md")
                absent = name == "removed"
                self.assertEqual(sources, [unit_phases.PlanSource.ABSENT if absent else unit_phases.PlanSource.UNAVAILABLE])
                label = f" ({machine})" if machine != "natedev" else ""
                self.assertIn(f"**{name}**{label} — {'idle' if absent else 'unknown'}", rendered)
                if absent:
                    self.assertEqual(detail_rows(rendered, name),
                        [DetailRow("Now", "Nothing to do", "No plan or queued work")])
                else:
                    self.assertNotIn("Nothing to do", rendered)

    def test_workers_join_the_open_pass_by_id_before_assignment(self) -> None:
        member = self.member("roles")
        roles = (("impl", "Implementation worker runs it"),
                 ("implement", "Implementation worker runs it"),
                 ("test", "Test worker runs it"),
                 ("fix", "Fix worker runs it"),
                 ("review", "Review worker runs it"),
                 ("astra-designer", "Designer runs it"),
                 ("other", "named-worker runs it"))
        for role, actor in roles:
            with self.subTest(role=role):
                _ = self.write_run(member, "roles", [("board", "board: Readable board")], [
                    self.phase_event("pass_started", "board", pass_instance_id="pass", pass_kind=role,
                                     worker_id="named-worker-id")])
                rendered = self.blocks([member], {}, workers=[census_worker("named-worker", member.id)])
                self.assertIn("**roles** — working", rendered)
                self.assertIn(("Now", "Readable board (board)", actor), detail_rows(rendered, "roles"))
                self.assertNotIn("board: Readable", rendered)
        for matched, closed, parent in ((True, False, member.id), (False, False, member.id),
                                       (True, True, member.id), (True, False, staff.StaffId("foreign"))):
            with self.subTest(matched=matched, closed=closed, parent=parent):
                tail = [self.phase_event("pass_started", "board", pass_instance_id="pass", pass_kind="test")]
                if closed:
                    tail.append(self.phase_event("pass_finished", "board", pass_instance_id="pass"))
                _ = self.write_run(member, "roles", [("board", "Readable board")], tail)
                rendered = self.blocks([member], {}, workers=[census_worker("fallback", parent,
                                            phase="board-instance" if matched else "another-instance")])
                if matched and not closed and parent == member.id:
                    self.assertIn(("Now", "Readable board (board)", "Test worker runs it"),
                                  detail_rows(rendered, "roles"))
                else:
                    expected = ("Test worker finished at time not recorded; director's next step not recorded"
                                if closed else "Director's current step not recorded")
                    self.assertIn(("Now", "Readable board (board)", expected),
                                  detail_rows(rendered, "roles"))
                    self.assertNotIn("— working", rendered)

    def test_board_shows_active_run_as_built_worker_work(self) -> None:
        member = self.member("document")
        worker = census_worker("writer", member.id)
        events: list[dict[str, object]] = [
            self.phase_event("phase_finished", "1", status="completed"),
            {"event_type": "pass_started", "phase_id": "as-built", "phase_title": "Run as-built",
             "phase_instance_id": "", "pass_instance_id": "writer", "pass_kind": "impl", "worker_id": worker.staff_id},
        ]
        plan = typed_record(self.root / "plan.md", "done")
        _ = self.write_run(member, "document", [("1", "Delivery 1")], events)

        rendered = self.blocks([member], {member.name: plan}, workers=[worker])

        self.assertIn("**document** — working", rendered)
        self.assertIn(("Now", "Run as-built", "Implementation worker runs it"), detail_rows(rendered, member.name))
        events.append({"event_type": "pass_finished", "phase_id": "as-built", "pass_instance_id": "writer"})
        _ = self.write_run(member, "document", [("1", "Delivery 1")], events)
        self.assertNotIn("Run as-built", self.blocks([member], {member.name: plan}, workers=[worker]))

    def test_task_is_the_newest_open_activity_before_the_open_pass(self) -> None:
        member = self.member("activity")
        tail = [self.phase_event("pass_started", "board", pass_instance_id="pass", pass_kind="impl"),
                self.phase_event("activity_started", "board", activity_instance_id="old", activity_text="writes the old report"),
                self.phase_event("activity_finished", "board", activity_instance_id="old"),
                self.phase_event("activity_started", "board", activity_instance_id="new", activity_text="reviews the fixes")]
        _ = self.write_run(member, "activity", [("board", "Readable board")], tail)
        rendered = self.blocks([member], {})
        self.assertIn("**activity** — working", rendered)
        self.assertIn(("Now", "Readable board (board)", "Director reviews the fixes"),
                      detail_rows(rendered, "activity"))
        self.assertNotIn("old report", rendered)
        for duplicate in (False, True):
            with self.subTest(duplicate=duplicate):
                actors = [self.phase_event("pass_started", "board", pass_instance_id="fix", pass_kind="fix",
                                           worker_id="fixer-id")]
                workers = [census_worker("fixer", member.id)]
                if duplicate:
                    actors.append(self.phase_event("pass_started", "board", pass_instance_id="other-fix",
                                                   pass_kind="fix", worker_id="other-fixer-id"))
                    workers.append(census_worker("other-fixer", member.id))
                else:
                    actors.append(self.phase_event("activity_started", "board", activity_instance_id="review",
                                                   activity_text="reviews the fixes"))
                _ = self.write_run(member, "activity", [("board", "Readable board")], actors)
                rendered = self.blocks([member], {}, workers=workers)
                current = [row for row in detail_rows(rendered, "activity") if row.work == "Readable board (board)"]
                expected = "Fix worker runs it" + ("" if duplicate else "; director reviews the fixes")
                self.assertEqual(current, [DetailRow("Now", "Readable board (board)", expected)])
                self.assertEqual(rendered.count("Fix worker runs it"), 1)
                self.assertNotIn("| Now |  |", rendered)
        tail.append(self.phase_event("activity_finished", "board", activity_instance_id="new",
                                    timestamp_epoch=datetime(2026, 11, 15, 17, 57, tzinfo=UTC).timestamp()))
        _ = self.write_run(member, "activity", [("board", "Readable board")], tail)
        for status in ("idle", "busy"):
            with self.subTest(status=status):
                rendered = self.blocks([member], {}, statuses=[status])
                expected = "Director activity finished at 17:57; director's next step not recorded"
                self.assertIn(("Now", "Readable board (board)", expected), detail_rows(rendered, "activity"))
                self.assertNotIn("reviews the fixes", rendered)

    def test_work_cells_keep_the_capital_at_the_start_of_a_title(self) -> None:
        member = self.member("inline")
        for title in ("The ten suites pass on the Mac", "Mac suites pass"):
            with self.subTest(title=title):
                _ = self.write_run(member, "inline", [("39", title)])
                busy = self.blocks([member], {}, statuses=["busy"])
                self.assertIn(("Now", title + " (39)",
                               "Director's current step not recorded"),
                              detail_rows(busy, "inline"))
                idle = self.blocks([member], {}, statuses=["idle"])
                self.assertIn(("Now", title + " (39)", "Director's current step not recorded"),
                              detail_rows(idle, "inline"))

    def test_queue_work_is_a_short_title_with_a_capital_only_for_a_plain_word(self) -> None:
        cases = [
            ("startlock: detached_runs.py completion callback must not take .start.lock again (recursive); "
             + "test a cancelled run (sdlc ee7cfccd; after acctload)",
             "detached_runs.py completion callback must not take .start.lock again (startlock)"),
            ("acctcolor: one #rrggbb color per account in statusline.conf account.<label>; every reader accepts it",
             "One #rrggbb color per account in statusline.conf account.<label> (acctcolor)"),
            ("acctchooser: swatch and picker popup on the console Accounts page (Try, Save, Cancel); Save through tune.change",
             "Swatch and picker popup on the console Accounts page (acctchooser)"),
            ("Review delivery", "Review delivery"),
            ("(note)", "(note)"),
            ("  (only   note)  ", "(only note)"),
            ("task (outer (inner) note); extra", "Task"),
            ("queue: task (outer (inner) note); extra", "Task (queue)"),
        ]
        for text, work in cases:
            with self.subTest(text=text):
                land = land_queue.LandView({}, land_queue.NoLine(), {}, frozenset(), {})
                item = unit_phases.queued_text(unit_queue.QueuedItem(text), None, land,
                                               now=0, zone=ZoneInfo("America/New_York"))
                self.assertEqual(item, unit_phases.WorkItem(work, "Ready"))
                self.assertTrue(item.work)

    def test_no_task_is_shown_once_its_step_or_phase_has_closed(self) -> None:
        member = self.member("closed")
        finished = datetime(2026, 11, 15, 17, 57, tzinfo=UTC).timestamp()
        for terminal in ("pass_finished", "phase_finished"):
            with self.subTest(terminal=terminal):
                tail = [self.phase_event("pass_started", "work", pass_instance_id="pass", pass_kind="impl", worker_id="writer-id"),
                        self.phase_event(terminal, "work", pass_instance_id="pass", pass_kind="impl", status="completed",
                                         timestamp_epoch=finished, phase_elapsed_seconds=99)]
                _ = self.write_run(member, "closed", [("work", "Write the board")], tail)
                rendered = self.blocks([member], {}, workers=[census_worker("writer", member.id)])
                self.assertNotIn("Implementation worker runs it", rendered)
                self.assertNotIn("— working", rendered)
                if terminal == "pass_finished":
                    self.assertIn(("Now", "Write the board (work)",
                                   "Implementation worker finished at 17:57; director's next step not recorded"),
                                  detail_rows(rendered, member.name))

    def test_table_shows_census_workers_with_their_runs(self) -> None:
        member = self.member("runs")
        _ = self.write_run(member, "runs", [("test", "Check the board")], [
            self.phase_event("pass_started", "test", pass_instance_id="pass", pass_kind="test", worker_id="tester-id")])
        cases: tuple[tuple[census.RunState, str, str], ...] = (
            ("running", "working", "Test worker runs Board tests"),
            ("finished_queued", "unknown", "Worker finished; director has not read the result"),
            ("missing", "unknown", "Worker activity not recorded"))
        for state, bucket, expected in cases:
            with self.subTest(state=state):
                worker = census_worker("tester", member.id, status="idle",
                    runs=[census.CensusRun("Board tests", 100, state)])
                rendered = self.blocks([member], {}, workers=[worker])
                self.assertIn(f"**runs** — {bucket}", rendered)
                self.assertIn(("Now", "Check the board (test)", expected), detail_rows(rendered, "runs"))

    def test_each_open_phase_has_its_work_eta_wait_and_recorded_workers(self) -> None:
        member = self.member("parallel")
        holder = self.member("builder")
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        tail = [self.phase_event("pass_started", "10", pass_instance_id="test", pass_kind="test", worker_id="tester-id"),
                self.phase_event("pass_started", "8", pass_instance_id="repair", pass_kind="fix", worker_id="repair-id"),
                self.phase_event("eta_stated", "8", eta_phase_id="8", eta_at=now - 300, timestamp_epoch=now - 600),
                self.phase_event("eta_stated", "10", eta_phase_id="10", eta_at=now + 600, timestamp_epoch=now - 600),
                self.phase_event("wait_started", "8", wait_id="memory", wait_kind="memory", wait_reason="memory admission",
                    pass_instance_id="repair",
                    wait_started_epoch=now - 120, holder={"state": "NamedHolder", "resource_kind": "memory",
                        "resource": "build", "holder": {"state": "UnitHolder", "unit": "old-builder"}}),
                self.phase_event("wait_holder_seen", "8", wait_id="memory", timestamp_epoch=now - 30,
                    holder={"state": "NamedHolder", "resource_kind": "memory", "resource": "build",
                            "holder": {"state": "SessionHolder", "session_id": holder.current_session}})]
        _ = self.write_run(member, "parallel", [("10", "Verify delivery"), ("8", "Repair delivery"),
                                                ("extra", "Read the report")], tail)
        record: dict[str, object] = {"phases": [
            {"phase": "8", "title": "Repair delivery", "status": "running"},
            {"phase": "10", "title": "Verify delivery", "status": "running"},
            {"phase": "12", "title": "Later delivery", "status": "todo"}]}
        with patch.object(plan_history, "read_run_history", wraps=plan_history.read_run_history) as reads:
            rendered = self.blocks([member], {"parallel": record},
                workers=[census_worker("tester", member.id), census_worker("repair", member.id)])
        self.assertEqual(reads.call_count, 1)
        rows = detail_rows(rendered, "parallel")
        self.assertIn(("Also", "Verify delivery (10)", "Test worker runs it; ETA 18:10"), rows)
        self.assertIn(("Also", "Repair delivery (8)", "Needs build memory in use by builder; since 17:58; ETA 17:55, late 5m"), rows)
        self.assertEqual(sum(row.state.count("ETA 17:55, late 5m") for row in rows), 1)
        self.assertEqual(sum(row.state.count("ETA 18:10") for row in rows), 1)
        self.assertEqual(sum(row.state.count("ETA ") for row in rows), 2)
        self.assertIn(("Now", "Read the report (extra)", "Director's current step not recorded"), rows)
        self.assertIn(("Next", "Later delivery (12)", "Not started"), rows)
        self.assertNotIn("old-builder", rendered)
        self.assertNotIn(holder.current_session, rendered)
        self.assertEqual(rendered.splitlines()[0],
            "working 1 · waiting to merge 0 · waiting on other work 0 · idle 0 · 1 units")

    def test_board_uses_only_open_instances_from_the_recorder(self) -> None:
        member = self.member("parallel")
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        _ = self.write_run(member, "parallel", [("old", "Set aside"), ("one", "First"), ("two", "Second")],
                           started=now - 123)
        state_path = self.root / "runs/parallel" / unit_runs.STATE_FILE
        state = cast(dict[str, object], json.loads(state_path.read_text()))
        state["open_phases"] = cast(list[dict[str, object]], state["open_phases"])[1:]
        _ = state_path.write_text(json.dumps(state))

        rendered = self.blocks([member], {})
        self.assertNotIn("old ·", rendered)
        self.assertNotIn("Set aside (old)", rendered)
        self.assertIn("one · 2m elapsed", rendered)
        self.assertIn("two · 2m elapsed", rendered)

    def test_status_requires_checked_presence_and_activity(self) -> None:
        owner = fixture_member("showrunner", name="status-owner")
        member = fixture_member("unit", name="listed", parent=owner.id,
            worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        listed = unit("listed", live("listed"))
        mac = listed._replace(machine="mac")
        unrecorded = unit("unrecorded", live("unrecorded"))
        absent = listed._replace(session=None, status="exited", owner=unit_lookup.ProvedAbsentUnit())
        standalone = listed._replace(session=None, status="busy", owner=unit_lookup.ProvedLiveUnit(live("listed")))
        failed = census.CensusFailed("census exited 2: bad config")
        cases: list[tuple[census.Census | census.CensusFailed, live_units.LiveUnit, str]] = [
            (tiles(sessions=[session_of(member, "busy")]), listed, "unknown"),
            (tiles(sessions=[session_of(member, "paused")]), mac, "unknown"),
            (tiles(sessions=[session_of(member, None)]), listed, "unknown"),
            (tiles(sessions=[census.CensusSession("listed-id", "busy")]), listed, "unknown"),
            (tiles(sessions=[census.CensusSession("unrecorded-id", "idle")]), unrecorded, "unknown"),
            (tiles(sessions=[session_of(member, "busy")]), absent, "exited"),
            (tiles(sessions=[session_of(member, "exited")]), listed, "unknown"),
            (tiles(sessions=[session_of(member, "paused")]), standalone, "busy"),
            (LOCAL, listed, "unknown"),
            (LOCAL, listed._replace(machine=""), "unknown"),
            (LOCAL, mac, "unknown"),
            (LOCAL._replace(machines=(census.CensusMachine("natedev", census.CensusMachineReachability.NOT_REACHED),)),
             listed, "unknown"),
            (failed, listed, "unknown")]
        for read, selected, expected in cases:
            with self.subTest(read=read, machine=selected.machine):
                self.assertEqual(unit_phases.director_status(selected), expected)

    def test_resource_waits_held_by_the_same_unit_count_as_working(self) -> None:
        member = self.member("style")
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        for resource in ("memory", "slot"):
            for worker_wait in (False, True):
                for holder, bucket, label in (
                        ({"state": "UnitHolder", "unit": "style"}, "working", "style"),
                        ({"state": "SessionHolder", "session_id": member.current_session}, "working", "style"),
                        ({"state": "UnitHolder", "unit": "builder"}, "waiting on other work", "builder"),
                        ({}, "waiting on other work", "")):
                    with self.subTest(resource=resource, worker=worker_wait, holder=holder):
                        tail = [self.phase_event("pass_started", "work", pass_instance_id="test",
                                                 pass_kind="test", worker_id="tester-id")] if worker_wait else []
                        tail.append(self.phase_event("wait_started", "work", wait_id="resource", wait_kind=resource,
                            wait_reason="memory admission" if resource == "memory" else "build queue",
                            pass_instance_id="test" if worker_wait else "", wait_started_epoch=now - 120,
                            holder={"state": "NamedHolder", "resource_kind": resource, "resource": "build", "holder": holder}))
                        _ = self.write_run(member, "resource-wait", [("work", "Check delivery")], tail)
                        read = tiles(workers=[census_worker("tester", member.id, status="idle")] if worker_wait else [],
                            sessions=[census.CensusSession(member.current_session, "idle",
                                () if worker_wait else (census.CensusShell("Build delivery", now - 120),))])
                        rendered = unit_phases.table([unit("style", live("style"))], {}, repository=self.root, now=now,
                                                     zone=ZoneInfo("UTC"), census_read=read)
                        self.assertIn(f"**style** — {bucket}", rendered)
                        self.assertIn("working 1" if bucket == "working" else "waiting on other work 1", rendered.splitlines()[0])
                        state = (f"Needs build memory in use by {label}" if resource == "memory"
                                 else f"Waits for a build slot used by {label}") if label else (
                                     "Waits for memory admission; holder not recorded" if resource == "memory"
                                     else "Waits for build queue; holder not recorded")
                        self.assertIn(("Now", "Check delivery (work)", state + "; since 17:58"), detail_rows(rendered, "style"))

    def test_partial_census_identity_does_not_join_shell_work(self) -> None:
        machine = remote.local_machine()
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        units: list[live_units.LiveUnit] = []
        rows: list[dict[str, object]] = []
        for name, pid, command in (("verified", 321, "Verified command"), ("partial", 322, "Unverified command")):
            member = self.member(name)
            generation = session_staff.ProvedProcessGeneration(pid, "30352793")
            claude = live(name)._replace(session_id=member.current_session, pid=pid, activity="idle")
            units.append(unit(name, claude)._replace(owner=unit_lookup.ProvedLiveUnit(claude, generation)))
            rows.append({"session": member.current_session, "machine": machine, "pid": pid,
                         "process_start": generation.started, "shells": [{"name": command}]})
        verified, partial = rows

        for missing in ("machine", "pid", "process_start"):
            with self.subTest(missing=missing):
                read = census.parse(json.dumps({
                    "schema": 2, "machines": [{"name": machine, "reachable": True}], "workers": [],
                    "sessions": [verified, {key: value for key, value in partial.items() if key != missing}],
                }))
                output = unit_phases.table(units, {}, repository=self.root, now=now, zone=ZoneInfo("UTC"),
                                           census_read=read)
                self.assertIn("working 1", output.splitlines()[0])
                self.assertIn("idle 0 · unknown 1", output.splitlines()[0])
                self.assertIn(("Now", "Verified command", "Runs in the background"), detail_rows(output, "verified"))
                self.assertIn(("Now", "Not recorded", "Director shell work cannot be verified"),
                              detail_rows(output, "partial"))
                self.assertNotIn("Unverified command", output)

    def test_notes_name_verified_background_commands_and_a_sent_checkpoint(self) -> None:
        member = self.member("shells")
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        read = tiles(sessions=[census.CensusSession(member.current_session, "busy", (
            census.CensusShell("Run the AWS gate", now - 720), census.CensusShell("Watch CI", None)))])
        rendered = unit_phases.table([unit("shells", live("shells"))], {}, repository=self.root, now=now, zone=ZoneInfo("UTC"), census_read=read)
        self.assertIn("idle 0 · unknown 1", rendered.splitlines()[0])
        self.assertIn("**shells** — unknown", rendered)
        self.assertIn(("Now", "Not recorded", "Director shell work cannot be verified"), detail_rows(rendered, "shells"))
        self.assertNotIn("Nothing to do", rendered)
        self.assertNotIn("Run the AWS gate", rendered)
        self.assertNotIn("Watch CI", rendered)

        machine = remote.local_machine()
        other_machine = "natedev" if machine == "mac" else "mac"
        generation = session_staff.ProvedProcessGeneration(321, "30352793")
        claude = live("shells")._replace(session_id=member.current_session, pid=generation.pid, activity="shell")
        selected = unit("shells", claude)
        codex = unit_lookup.LabeledSession("shells", unit_lookup.ClaudeUnknown("no Claude registry record"),
            HerdrPlace("codex", "w1:p1"), process=session_staff.ProvedCodexPaneProcess(generation.pid, "codex"),
            identity=unit_lookup.LiveSession(member.current_session), generation=generation)
        verified = read.sessions[0]._replace(machine=machine, pid=generation.pid, process_start=generation.started)
        pid_mismatch = verified._replace(pid=322)
        start_mismatch = verified._replace(process_start="30352794")
        machine_mismatch = verified._replace(machine=other_machine)
        stale_shell = machine_mismatch._replace(shells=(census.CensusShell("Old command", None),))
        pair_absent = verified._replace(pid=census.CensusProcessUnreported(), process_start=census.CensusProcessUnreported())
        for owner in (unit_lookup.ProvedLiveUnit(claude, generation), unit_lookup.ProvedLiveUnit(codex)):
            for case, sessions, matches in (
                    ("match", (verified,), True),
                    ("mixed", (stale_shell, verified), True),
                    ("PID mismatch", (pid_mismatch,), False),
                    ("start mismatch", (start_mismatch,), False),
                    ("machine mismatch", (machine_mismatch,), False),
                    ("pair absent", (pair_absent,), False),
                    ("old census", read.sessions, False)):
                with self.subTest(owner=type(owner.owner).__name__, case=case):
                    output = unit_phases.table([selected._replace(owner=owner)], {}, repository=self.root,
                        now=now, zone=ZoneInfo("UTC"), census_read=tiles(sessions=sessions))
                    rows = detail_rows(output, "shells")
                    if matches:
                        self.assertIn("working 1", output.splitlines()[0])
                        self.assertIn(("Now", "Run the AWS gate", "Runs in the background"), rows)
                        self.assertIn(("Also", "Watch CI", "Runs in the background"), rows)
                    else:
                        self.assertIn("idle 0 · unknown 1", output.splitlines()[0])
                        self.assertIn(("Now", "Not recorded", "Director shell work cannot be verified"), rows)
                        self.assertNotIn("Run the AWS gate", output)
                        self.assertNotIn("Watch CI", output)
                    self.assertNotIn("Old command", output)
                    self.assertNotIn("Nothing to do", output)

        empty_match = verified._replace(shells=())
        for case, sessions, idle in (
                ("empty match", (empty_match,), True),
                ("empty match beside stale work", (stale_shell, empty_match), True),
                ("empty PID mismatch", (pid_mismatch._replace(shells=()),), False),
                ("empty start mismatch", (start_mismatch._replace(shells=()),), False),
                ("empty machine mismatch", (machine_mismatch._replace(shells=()),), False),
                ("empty pair absent", (pair_absent._replace(shells=()),), False),
                ("empty legacy row", (read.sessions[0]._replace(shells=()),), False)):
            with self.subTest(case=case):
                idle_owner = unit_lookup.ProvedLiveUnit(claude._replace(activity="idle"), generation)
                output = unit_phases.table([selected._replace(owner=idle_owner)], {}, repository=self.root,
                    now=now, zone=ZoneInfo("UTC"), census_read=tiles(sessions=sessions))
                rows = detail_rows(output, "shells")
                if idle:
                    self.assertIn("idle 1", output.splitlines()[0])
                    self.assertIn(("Now", "Nothing to do", "No plan or queued work"), rows)
                else:
                    self.assertIn("idle 0 · unknown 1", output.splitlines()[0])
                    self.assertIn(("Now", "Not recorded", "Director shell work cannot be verified"), rows)
                    self.assertNotIn("Nothing to do", output)
                self.assertNotIn("Old command", output)

        with self.subTest(case="empty match with checked shell activity"):
            output = unit_phases.table([selected._replace(owner=unit_lookup.ProvedLiveUnit(claude, generation))], {},
                repository=self.root, now=now, zone=ZoneInfo("UTC"), census_read=tiles(sessions=(empty_match,)))
            self.assertIn("idle 0 · unknown 1", output.splitlines()[0])
            self.assertIn(("Now", "Not recorded", "Director shell work cannot be verified"),
                          detail_rows(output, "shells"))
            self.assertNotIn("Nothing to do", output)

        with self.subTest(case="blank shell name"):
            blank_name = verified._replace(shells=(census.CensusShell(" \t ", None),))
            output = unit_phases.table([selected._replace(owner=unit_lookup.ProvedLiveUnit(claude, generation))], {},
                repository=self.root, now=now, zone=ZoneInfo("UTC"), census_read=tiles(sessions=(blank_name,)))
            self.assertIn(("Now", "Unnamed background command", "Runs in the background"),
                          detail_rows(output, "shells"))

        # A malformed start prevents the board from using the census.
        malformed = census.parse(json.dumps({
            "schema": 2, "machines": [], "workers": [],
            "sessions": [{"session": member.current_session, "machine": machine, "pid": generation.pid,
                          "process_start": None, "shells": [{"name": "Run the AWS gate"}]}],
        }))
        self.assertIsInstance(malformed, census.CensusFailed)
        output = unit_phases.table([selected._replace(owner=unit_lookup.ProvedLiveUnit(claude, generation))], {},
            repository=self.root, now=now, zone=ZoneInfo("UTC"), census_read=malformed)
        self.assertIn("idle 0 · unknown 1", output.splitlines()[0])
        self.assertNotIn("Run the AWS gate", output)
        self.assertNotIn("Nothing to do", output)

        paused = replace(member, paused=staff.Paused("2026-11-15T17:00:00+00:00", "showrunner", "review the board"))
        idle_owner = unit_lookup.ProvedLiveUnit(claude._replace(activity="idle"), generation)
        paused_unit = selected._replace(member=paused, owner=idle_owner, lifecycle="paused")
        for evidence, count in ((tiles(sessions=(empty_match,)), "idle 1"), (malformed, "idle 0 · unknown 1")):
            with self.subTest(case="paused with live owner", census_failed=isinstance(evidence, census.CensusFailed)):
                output = unit_phases.table([paused_unit], {}, repository=self.root, now=now, zone=ZoneInfo("UTC"),
                    census_read=evidence)
                self.assertIn(count, output.splitlines()[0])
                self.assertNotIn("Nothing to do", output)

        local_row = {"session": member.current_session, "machine": machine,
                     "pid": generation.pid, "process_start": generation.started}
        machine_cases: tuple[tuple[str, bool, list[dict[str, object]], str], ...] = (
            ("local timeout", False, [], "idle 0 · unknown 1"),
            ("remote timeout with no local commands", True, [{**local_row, "shells": []}], "idle 1"),
            ("remote timeout with a local command", True,
             [{**local_row, "shells": [{"name": "Run the AWS gate"}]}], "working 1"))
        for case, local_reached, sessions, count in machine_cases:
            evidence = census.parse(json.dumps({
                "schema": 2, "workers": [], "sessions": sessions,
                "machines": [{"name": machine, "reachable": local_reached,
                              "error": None if local_reached else "timed out"},
                             {"name": other_machine, "reachable": not local_reached,
                              "error": "timed out" if local_reached else None}],
            }))
            assert isinstance(evidence, census.Census)
            directors = [selected._replace(owner=idle_owner), paused_unit]
            if not local_reached:
                directors.append(selected._replace(owner=unit_lookup.ProvedAbsentUnit()))
            for director in directors:
                with self.subTest(case=case, lifecycle=director.lifecycle, owner=type(director.owner).__name__):
                    output = unit_phases.table([director], {}, repository=self.root, now=now, zone=ZoneInfo("UTC"),
                        census_read=evidence)
                    self.assertIn(count, output.splitlines()[0])
                    rows = detail_rows(output, "shells")
                    if not local_reached:
                        self.assertIn(("Now", "Not recorded", "Director shell work cannot be verified"), rows)
                        self.assertNotIn("Nothing to do", output)
                    if case == "remote timeout with a local command":
                        self.assertIn(("Now", "Run the AWS gate", "Runs in the background"), rows)

        for resource, reason, holder, expected in (
                ("memory", "memory admission", {"state": "NamedHolder", "resource_kind": "memory", "resource": "build",
                            "holder": {"state": "UnitHolder", "unit": "builder"}},
                 "Needs build memory in use by builder; since 17:58"),
                ("slot", "build queue", {"state": "NamedHolder", "resource_kind": "slot", "resource": "build",
                          "holder": {"state": "UnitHolder", "unit": "builder"}},
                 "Waits for a build slot used by builder; since 17:58"),
                ("lock", "review lock", {"state": "NamedHolder", "resource_kind": "lock", "resource": "review",
                          "holder": {"state": "UnitHolder", "unit": "builder"}},
                 "Waits for review lock, in use by builder; since 17:58"),
                ("memory", "memory admission", {"state": "HolderNotNamed", "reason": "not recorded"},
                 "Waits for memory admission; holder not recorded; since 17:58")):
            with self.subTest(resource=resource, holder=holder):
                _ = self.write_run(member, "shells", [("work", "Check delivery")], [
                    self.phase_event("wait_started", "work", wait_id="wait", wait_kind=resource,
                                     wait_reason=reason, wait_started_epoch=now - 120, holder=holder)])
                read = tiles(sessions=[census.CensusSession(member.current_session, "idle",
                    (census.CensusShell("Build delivery", now - 120),))])
                rendered = unit_phases.table([unit("shells", live("shells"))], {}, repository=self.root, now=now,
                                             zone=ZoneInfo("UTC"), census_read=read)
                self.assertIn("**shells** — waiting on other work", rendered)
                rows = detail_rows(rendered, "shells")
                self.assertEqual(rows.count(DetailRow("Now", "Check delivery (work)", expected)), 1)
                self.assertNotIn("Build delivery", [row.work for row in rows])
                self.assertNotIn("held by", rendered)

        events: list[dict[str, object]] = [
            {"event_type": "phase_started", "phase_id": "images", "phase_instance_id": "images"},
            {"event_type": "activity_started", "phase_instance_id": "images", "activity": "write the card"},
            {"event_type": "checkpoint", "phase_instance_id": "images", "checkpoint_commit": "c" * 40},
            {"event_type": "eta_stated", "phase_instance_id": "images", "eta_phase_id": "images"}]
        failed: land_runs.LandResult = {"commit": "c" * 40, "production": "sdlc", "unit": "shells", "phase": "images",
            "landed": False, "step": "red", "state": "failed", "detail": "test_cards red\nmore",
            "time": "2026-11-15T17:50:00+00:00"}
        landed: land_runs.LandResult = {**failed, "landed": True, "step": "", "state": "", "detail": ""}
        legacy_record = {key: value for key, value in failed.items() if key != "production"}
        legacy = cast(land_runs.LandResult, cast(object, legacy_record))
        second = {"d" * 40: land_queue.Place(1, "other first", "other first"),
                  "c" * 9: land_queue.Place(2, "show images", "shells images")}
        carrier = {"c" * 40: land_queue.Place(3, "show batch", "builder carrier")}
        views: list[tuple[land_queue.LandView, str]] = [
            (land_queue.LandView({}, land_queue.NoLine(), {}, frozenset(), {}),
             "Checkpoint ccccccccc at time not recorded; not in sdlc's merge line"),
            (land_queue.LandView({"c" * 9: "shells images"}, {}, {}, frozenset(), {}), "sdlc merges it now"),
            (land_queue.LandView({"d" * 40: "other first"}, {}, {}, frozenset(), {}),
             "Checkpoint ccccccccc at time not recorded; not in sdlc's merge line"),
            (land_queue.LandView({}, second, {}, frozenset(), {}), "2nd in sdlc's merge line"),
            (land_queue.LandView({}, second, {"c" * 40: failed}, frozenset(), {}),
             "2nd in sdlc's merge line"),
            (land_queue.LandView({}, second, {"c" * 40: landed}, frozenset(), {}), "2nd in sdlc's merge line"),
            (land_queue.LandView({}, {}, {"c" * 12: failed}, frozenset(), {}),
             "sdlc cannot merge it: test_cards red"),
            (land_queue.LandView({}, {}, {"c" * 12: legacy}, frozenset(), {}),
             "sdlc cannot merge it: test_cards red"),
            (land_queue.LandView({}, {}, {"c" * 12: {**failed, "production": "builds"}}, frozenset(), {}),
             "builds cannot merge it: test_cards red"),
            (land_queue.LandView({}, {}, {"c" * 40: landed}, frozenset(), {}), ""),
            (land_queue.LandView({"c" * 40: "shells images"}, second, {"c" * 40: failed}, frozenset(), {}), "sdlc merges it now"),
            (land_queue.LandView({}, {}, {}, frozenset(), carrier), "3rd in sdlc's merge line"),
            (land_queue.LandView({}, {}, {"c" * 40: failed}, frozenset(), carrier),
             "3rd in sdlc's merge line"),
            (land_queue.LandView({}, {}, {"c" * 40: landed}, frozenset(), carrier), ""),
            (land_queue.LandView({}, second, {}, frozenset(), carrier), "2nd in sdlc's merge line"),
            (land_queue.LandView({}, {}, {}, frozenset({"c" * 40}), {}), "sdlc merges it now"),
        ]
        for view, expected in views:
            with self.subTest(merge=expected):
                result = unit_phases.unit_lands("shells", view, open_sent={"images": unit_phases.phase_sent_work(events)},
                    now=now, zone=ZoneInfo("UTC"), on_main=lambda _commit: False, production="sdlc")
                if not expected:
                    self.assertEqual(result.entries, ())
                    self.assertFalse(result.pending)
                    _ = self.write_run(member, "landed-open", [("images", "Images")], [
                        self.phase_event("checkpoint", "images", checkpoint_commit="c" * 40)])
                    with patch.object(land_queue, "land_view", return_value=view):
                        rendered = self.blocks([member], {})
                    self.assertNotIn("Images (images)", [row.work for row in detail_rows(rendered, member.name)])
                    self.assertNotIn("merged it", rendered)
                    continue
                matching = [entry for entry in result.entries
                            if entry.work == "Images" and expected.casefold() in entry.state_text.casefold()]
                self.assertTrue(matching, result.entries)
                for entry in matching:
                    self.assertEqual(entry.state_text, expected)
                    self.assertFalse(entry.state_text.endswith("."), entry)
        legacy_view = land_queue.LandView({}, {}, {legacy["commit"]: legacy}, frozenset(), {})
        without_parent = unit_phases.unit_lands("shells", legacy_view, open_sent={}, now=now, zone=ZoneInfo("UTC"),
                                               on_main=lambda _: False)
        self.assertEqual(without_parent.entries, (unit_phases.WorkItem(
            "Images", "The production cannot merge it: test_cards red"),))
        for kind in ("phase_started", "pass_started", "activity_started"):
            with self.subTest(restarted=kind):
                self.assertIsInstance(unit_phases.phase_sent_work([*events, {"event_type": kind}]), unit_phases.NoSentWork)
        self.assertIsInstance(unit_phases.phase_sent_work(events[:2]), unit_phases.NoSentWork)

    def test_checkpoint_outside_the_merge_line_names_its_hash_and_recorded_time(self) -> None:
        member = self.member("devtools")
        _ = self.repository()
        commit = "e34ccac01" + "2" * 31
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        at = datetime(2026, 11, 15, 17, 20, tzinfo=UTC).timestamp()
        view = land_queue.LandView({}, {}, {}, frozenset(), {})
        for zone, recorded, expected in (
                ("UTC", at, "17:20"), ("America/New_York", at, "12:20"),
                ("America/New_York", at - 14 * 3600, "2026-11-14 22:20")):
            with self.subTest(zone=zone, recorded=recorded):
                path = self.write_run(member, "checkpoint", [("acctload", "Load the account")], [
                    self.phase_event("checkpoint", "acctload", checkpoint_commit="a" * 40, timestamp_epoch=at - 86400),
                    self.phase_event("checkpoint", "acctload", checkpoint_commit=commit, timestamp_epoch=recorded)])
                with (patch.object(land_queue, "land_view", return_value=view),
                      patch.object(plan_history, "read_run_history", wraps=plan_history.read_run_history) as reads):
                    rendered = unit_phases.table([unit(member.name, live(member.name))], {}, repository=self.root, now=now,
                        zone=ZoneInfo(zone), columns=1000, census_read=tiles(sessions=[session_of(member, "idle")]))
                self.assertIn(("Now", "Load the account (acctload)",
                               f"Checkpoint e34ccac01 at {expected}; not in sdlc's merge line"),
                              detail_rows(rendered, member.name))
                self.assertEqual([call.args[0] for call in reads.call_args_list], [path])
                self.assertNotIn("Merge submission", rendered)
        sent = unit_phases.phase_sent_work([
            {"event_type": "checkpoint", "checkpoint_commit": commit, "timestamp_epoch": at}])
        self.assertEqual(sent, unit_phases.SentCommit(commit, at))
        result = unit_phases.unit_lands("devtools", view, open_sent={"acctload": sent},
                                       now=now, zone=ZoneInfo("UTC"), on_main=lambda _: False)
        self.assertEqual(result.entries, (unit_phases.WorkItem("Acctload",
                         "Checkpoint e34ccac01 at 17:20; not in the merge line"),))

    def test_board_lists_each_reported_local_checkpoint_file(self) -> None:
        member = self.member("devtools")
        _ = self.repository()
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        _ = self.write_run(member, "checkpoint", [
            ("acctload", "Load the account"), ("release", "Release the package")], [
            self.phase_event("checkpoint", "acctload", checkpoint_commit="a" * 40, timestamp_epoch=now - 600),
            self.phase_event("checkpoint", "release", checkpoint_commit="b" * 40, timestamp_epoch=now - 300)])
        state = self.root / "stall-watch"
        first = checkpoint_store.Checkpoint(
            member.id, "acctload", "a" * 40, now - 600, self.root, "first", reported=now - 120)
        second = first._replace(commit="c" * 40, time=now - 540, event_id="second")
        unreported = first._replace(phase="release", commit="d" * 40, event_id="unreported", reported=None)
        for record in (first, second, unreported):
            self.assertTrue(checkpoint_store.save(state, record))
        before = {path: path.read_bytes() for path in state.rglob("*.json")}
        view = land_queue.LandView({}, {}, {}, frozenset(), {})
        with patch.object(land_queue, "land_view", return_value=view):
            rows = detail_rows(self.blocks([member], {}), member.name)
        self.assertCountEqual([row.state for row in rows if row.work == "Load the account (acctload)"], [
            "Checkpoint aaaaaaaaa at 17:50; reported 17:58",
            "Checkpoint ccccccccc at 17:51; reported 17:58",
        ])
        self.assertEqual([row.state for row in rows if row.work == "Release the package (release)"],
                         ["Checkpoint bbbbbbbbb at 17:55; not in sdlc's merge line"])
        self.assertEqual({path: path.read_bytes() for path in state.rglob("*.json")}, before)

    def test_board_lists_only_overdue_checkpoints_outside_the_merge_line(self) -> None:
        member = self.member("devtools")
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        base = self.repository()
        carried = commit_repository(self.root, "Carried checkpoint", allow_empty=True)
        tip = commit_repository(self.root, "Merge line tip", allow_empty=True)
        _ = self.git("switch", "-qc", "separate-checkpoint", base)
        commit = commit_repository(self.root, "Separate checkpoint", allow_empty=True)
        _ = self.git("switch", "-q", "main")
        integration = self.root / "integration"
        _ = self.git("worktree", "add", "-b", "integration", str(integration), tip)
        doc = self.root / "production.md"
        _ = doc.write_text(f"- **Merge checkout:** `{integration}`\n")
        owner_id = staff.StaffId("merge-owner")
        owner = staff.StaffRow(owner_id, "showrunner", "merge-owner", staff.StaffRoot(), current_session=owner_id,
                               doc=staff.LiveDoc("natedev", doc))
        snapshot = staff.StaffSnapshot((member, owner))
        pending = checkpoint_store.Checkpoint(member.id, "6", commit, now - 600, self.root, "first")
        reported = pending._replace(phase="7", event_id="second", reported=now - 120)
        fresh = pending._replace(phase="8", time=now - 300, event_id="fresh")
        queued = pending._replace(phase="9", commit=carried, event_id="queued")
        gate = self.root / "gate"
        gate.mkdir()
        _ = (gate / "land_queue.json").write_text(json.dumps([{"destination": owner.name, "commits": [tip]}]))
        with (patch.dict(os.environ, {"GATE_STATE_DIR": str(gate)}),
              patch.object(conf, "read", return_value=Mock(number=Mock(return_value=5))),
              patch.object(subprocess, "run", wraps=subprocess.run) as git):
            lines = unit_phases.orphan_checkpoint_lines([fresh, queued, pending, reported], snapshot,
                                                       now=now, zone=ZoneInfo("UTC"))
        self.assertTrue(git.call_args_list)
        self.assertTrue(all(cast(float, call.kwargs["timeout"]) > 0 for call in git.call_args_list))
        self.assertEqual(lines, [
            f"devtools phase 6: checkpoint {commit[:9]} at 17:50; report pending",
            f"devtools phase 7: checkpoint {commit[:9]} at 17:50; reported 17:58",
        ])

    def test_board_reports_the_repository_when_a_checkpoint_git_read_times_out(self) -> None:
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        commit = self.repository()
        record = checkpoint_store.Checkpoint("unit", "6", commit, now - 600, self.root, "first")
        with (patch.object(conf, "read", return_value=Mock(number=Mock(return_value=5))),
              patch.object(stranded_checkpoints, "git_check_seconds", return_value=2),
              patch.object(stranded_checkpoints, "merge_rows", return_value=stranded_checkpoints.MergeLine([])),
              patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 2)) as git,
              session_staff.anomalies() as anomalies):
            self.assertEqual(unit_phases.orphan_checkpoint_lines([record], staff.StaffSnapshot(()),
                                                                 now=now, zone=ZoneInfo("UTC")), [])
        self.assertGreater(cast(float, git.call_args.kwargs["timeout"]), 0)
        self.assertLessEqual(cast(float, git.call_args.kwargs["timeout"]), 2)
        self.assertTrue(any(f"{self.root}: Git cat-file exceeded its deadline" in line for line in anomalies))

    def test_board_requires_the_repository_and_commit_for_a_pending_notice(self) -> None:
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        _ = self.repository()
        commit = commit_repository(self.root, "Unmerged checkpoint", allow_empty=True)
        valid = checkpoint_store.Checkpoint("unit", "6", commit, now - 600, self.root, "first")
        missing_repository = valid._replace(phase="7", repository=self.root / "missing")
        missing_commit = valid._replace(phase="8", commit="1" * 40)
        with (patch.object(conf, "read", return_value=Mock(number=Mock(return_value=5))),
              patch.object(stranded_checkpoints, "merge_rows", return_value=stranded_checkpoints.MergeLine([])),
              session_staff.anomalies()):
            lines = unit_phases.orphan_checkpoint_lines([missing_repository, missing_commit, valid],
                                                       staff.StaffSnapshot(()), now=now, zone=ZoneInfo("UTC"))
        self.assertEqual(lines, [f"unit phase 6: checkpoint {commit[:9]} at 17:50; report pending"])

    def test_board_hides_pending_checkpoints_on_local_origin_main_without_fetching(self) -> None:
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        merged = self.repository()
        tip = commit_repository(self.root, "Advance origin main", allow_empty=True)
        _ = self.git("update-ref", "refs/remotes/origin/main", tip)
        pending = commit_repository(self.root, "Unmerged checkpoint", allow_empty=True)
        closed = checkpoint_store.Checkpoint("unit", "6", merged, now - 600, self.root, "merged")
        opened = closed._replace(phase="7", commit=pending, event_id="pending")
        with (patch.object(conf, "read", return_value=Mock(number=Mock(return_value=5))),
              patch.object(stranded_checkpoints, "merge_rows", return_value=stranded_checkpoints.MergeLine([])),
              patch.object(subprocess, "run", wraps=subprocess.run) as git):
            lines = unit_phases.orphan_checkpoint_lines([closed, opened], staff.StaffSnapshot(()),
                                                       now=now, zone=ZoneInfo("UTC"))
        self.assertEqual(lines, [f"unit phase 7: checkpoint {pending[:9]} at 17:50; report pending"])
        self.assertNotIn("fetch", [cast(list[str], call.args[0])[3] for call in git.call_args_list])

    def test_finished_checkpoints_remain_visible_until_they_merge(self) -> None:
        member = self.member("finished")
        dependent = self.member("dependent")
        _ = self.queue(dependent, unit_queue.QueuedItem("Review delivery", "finished/delivery"))
        base = self.repository()
        commit = commit_repository(self.root, "Finished delivery", allow_empty=True)
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        at = now - 600
        empty = land_queue.LandView({}, {}, {}, frozenset(), {})
        merged: land_runs.LandResult = {"commit": commit, "production": "sdlc", "unit": "finished", "phase": "delivery",
            "landed": True, "step": "", "state": "", "detail": "", "time": "2026-11-15T17:55:00+00:00"}
        cases = (
            ("outside", empty, f"Checkpoint {commit[:9]} at 17:50; not in sdlc's merge line"),
            ("unused", empty._replace(line=land_queue.NoLine()),
             f"Checkpoint {commit[:9]} at 17:50; not in sdlc's merge line"),
            ("in line", empty._replace(line={commit: land_queue.Place(2, "sdlc batch", "finished delivery")}),
             "2nd in sdlc's merge line"),
            ("running", empty._replace(running={commit: "finished delivery"}), "sdlc merges it now"),
            ("merged", empty._replace(results={commit: merged}), ""),
            ("on main", empty, ""))
        for name, view, expected in cases:
            for later_activity in (False, True):
                with self.subTest(state=name, later_activity=later_activity):
                    tail = [self.phase_event("checkpoint", "delivery", checkpoint_commit=base if name == "on main" else commit,
                                              timestamp_epoch=at),
                            self.phase_event("phase_finished", "delivery", status="completed", timestamp_epoch=at + 60)]
                    if later_activity:
                        tail.append(self.phase_event("activity_started", "delivery", activity_text="writes the phase report"))
                    if name in ("merged", "on main"):
                        tail.append({"event_type": "wait_started", "wait_scope": "unit", "target_work": "delivery",
                            "wait_id": "hold", "wait_by": "sdlc", "wait_reason": "the user approves delivery",
                            "wait_kind": "WaitingForUser", "wait_started_epoch": at + 120})
                    path = self.write_run(member, "finished", [("delivery", "Completed delivery")], tail)
                    with (patch.object(land_queue, "land_view", return_value=view),
                          patch.object(plan_history, "read_run_history", wraps=plan_history.read_run_history) as reads):
                        rendered = self.blocks([member, dependent], {})
                    rows = detail_rows(rendered, member.name)
                    if expected:
                        self.assertIn(("Now", "Completed delivery (delivery)", expected), rows)
                        self.assertIn("**finished** — waiting to merge", rendered)
                    else:
                        self.assertNotIn("Completed delivery (delivery)", [row.work for row in rows])
                    queue_rows = detail_rows(rendered, dependent.name)
                    self.assertEqual(any(row.state == "Ready" for row in queue_rows), not expected, queue_rows)
                    self.assertEqual([call.args[0] for call in reads.call_args_list], [path])

    def test_late_checkpoint_updates_pending_merges_and_dependencies_for_the_latest_attempt(self) -> None:
        member = self.member("finished")
        dependent = self.member("dependent")
        _ = self.queue(dependent, unit_queue.QueuedItem("Review delivery", "finished/delivery"))
        older_commit = self.repository()
        commit = commit_repository(self.root, "Finished delivery", allow_empty=True)
        at = datetime(2026, 11, 15, 17, 50, tzinfo=UTC).timestamp()
        _ = self.write_run(member, "late-checkpoint", [("delivery", "Delivery")], [
            self.phase_event("phase_finished", "delivery", status="completed"),
            self.phase_event("phase_started", "delivery", phase_title="Delivery", phase_instance_id="retry"),
            self.phase_event("phase_finished", "delivery", phase_instance_id="retry", status="completed"),
            self.phase_event("checkpoint", "delivery", phase_instance_id="retry",
                             checkpoint_commit=commit, timestamp_epoch=at),
            self.phase_event("activity_started", "delivery", phase_instance_id="retry",
                             activity_text="writes the phase report"),
            self.phase_event("checkpoint", "delivery", checkpoint_commit=older_commit, timestamp_epoch=at + 60),
        ])

        rendered = self.blocks([member, dependent], {})
        self.assertIn(("Now", "Delivery (delivery)", f"Checkpoint {commit[:9]} at 17:50; not in sdlc's merge line"),
                      detail_rows(rendered, member.name))
        self.assertIn(("Now", "Review delivery", "After finished phase delivery; merge position not recorded"),
                      detail_rows(rendered, dependent.name))

        _ = self.git("update-ref", "refs/remotes/origin/main", commit)
        rendered = self.blocks([member, dependent], {})
        self.assertNotIn("Delivery (delivery)", [row.work for row in detail_rows(rendered, member.name)])
        self.assertIn(("Next", "Review delivery", "Ready"), detail_rows(rendered, dependent.name))

    def test_finished_checkpoint_copies_share_main_and_checkpoint_reads(self) -> None:
        member = self.member("copies")
        other = self.member("shared")
        base = self.repository()
        _ = self.git("switch", "-q", "-c", "checkpoints")
        subject = "checkpoint(delivery): show each page title"
        with patch.dict(os.environ, {"GIT_AUTHOR_DATE": "2026-11-15T17:54:35+00:00"}):
            _ = (self.root / "delivery.txt").write_text("delivery\n")
            checkpoint = commit_repository(self.root, subject, "delivery.txt")
        with patch.dict(os.environ, {"GIT_AUTHOR_DATE": "2026-11-15T17:54:36+00:00"}):
            different_time = commit_repository(self.root, subject, allow_empty=True)
        with patch.dict(os.environ, {"GIT_AUTHOR_DATE": "2026-11-15T17:54:35+00:00"}):
            different_subject = commit_repository(self.root, "checkpoint(delivery): another title", allow_empty=True)
        _ = self.git("switch", "-q", "main")
        _ = (self.root / "main.txt").write_text("main progress\n")
        _ = commit_repository(self.root, "Main progress", "main.txt")
        with patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2026-11-15T17:55:22+00:00"}):
            _ = self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "cherry-pick", checkpoint)
        copied = self.git("rev-parse", "HEAD")
        _ = self.git("update-ref", "refs/remotes/origin/main", copied)
        self.assertNotEqual(checkpoint, copied)
        self.assertFalse(waits_on.on_main(self.root, checkpoint))
        phases = [("copied", checkpoint), ("repeated", checkpoint), ("different-time", different_time),
                  ("different-subject", different_subject), ("unreadable", "f" * 40),
                  ("subject", "a" * 40), ("result", "b" * 40), ("ancestry", base),
                  ("open-subject", "a" * 40), ("open-result", "d" * 40)]
        path = self.write_run(member, "copies", [(phase, phase.capitalize() + " delivery") for phase, _ in phases],
            [event for phase, commit in phases for event in (
                self.phase_event("checkpoint", phase, checkpoint_commit=commit, timestamp_epoch=100),
                self.phase_event("phase_finished", phase, status="completed"))
             if event["event_type"] == "checkpoint" or not phase.startswith("open-")])
        other_path = self.write_run(other, "shared-copy", [("copied", "Shared delivery")], [
            self.phase_event("checkpoint", "copied", checkpoint_commit=checkpoint),
            self.phase_event("phase_finished", "copied", status="completed")])
        landed: land_runs.LandResult = {"commit": "b" * 40, "production": "sdlc", "unit": member.name,
            "phase": "result", "landed": True, "step": "", "state": "", "detail": "", "time": "1970-01-01T00:03:20+00:00"}
        open_landed: land_runs.LandResult = {**landed, "commit": "d" * 40, "phase": "open-result", "time": "bad time"}
        view = land_queue.LandView({}, {}, {row["commit"]: row for row in (landed, open_landed)}, frozenset(), {})
        with (patch.object(land_queue, "land_view", return_value=view),
              patch.object(waits_on, "landed_phases", return_value={
                  (member.name, "subject"): waits_on.PhaseMerge("c" * 40, 200, "a" * 9),
                  (member.name, "open-subject"): waits_on.PhaseMerge("c" * 40, 50, "A" * 9)}),
              patch.object(waits_on, "main_commit_identities", wraps=waits_on.main_commit_identities) as main_reads,
              patch.object(waits_on, "copied_on_main", wraps=waits_on.copied_on_main) as checks,
              patch.object(waits_on, "git", wraps=waits_on.git) as git_reads,
              patch.object(plan_history, "read_run_history", wraps=plan_history.read_run_history) as run_reads):
            rendered = self.blocks([member, other], {})
        work = [row.work for row in detail_rows(rendered, member.name)]
        for phase in ("copied", "repeated", "subject", "result", "ancestry", "open-subject", "open-result"):
            self.assertNotIn(phase.capitalize() + f" delivery ({phase})", work)
        for phase in ("different-time", "different-subject", "unreadable"):
            self.assertIn(phase.capitalize() + f" delivery ({phase})", work)
        self.assertNotIn("Shared delivery (copied)", [row.work for row in detail_rows(rendered, other.name)])
        main_reads.assert_called_once_with(self.root)
        expected = [checkpoint, different_time, different_subject, "f" * 40]
        self.assertCountEqual([call.args[1] for call in checks.call_args_list], expected)
        self.assertCountEqual([call.args[-1] for call in git_reads.call_args_list if call.args[1] == "show"], expected)
        self.assertFalse(any(call.args[-1] in ("a" * 40, "b" * 40, "d" * 40)
                             for call in git_reads.call_args_list))
        self.assertEqual(sum(call.args[1:] == ("log", "origin/main", "--no-merges", "--format=%at%x00%s")
                             for call in git_reads.call_args_list), 1)
        self.assertCountEqual([call.args[0] for call in run_reads.call_args_list], [path, other_path])

    def test_main_reads_merge_evidence_from_the_production_checkout(self) -> None:
        _ = self.repository()
        repository = self.root / "cargo-liner"
        repository.mkdir()

        def git(*arguments: str) -> str:
            return subprocess.run(["git", "-C", str(repository), *arguments], check=True,
                                  capture_output=True, text=True).stdout.strip()

        _ = git("init", "-q", "-b", "main")
        base = commit_repository(repository, "Cargo base", allow_empty=True)
        _ = git("switch", "-q", "-c", "checkpoint")
        _ = (repository / "delivery").write_text("delivery\n")
        checkpoint = commit_repository(repository, "Cargo checkpoint", "delivery")
        pending = commit_repository(repository, "Cargo pending", allow_empty=True)
        carrier = commit_repository(repository, "Cargo carrier", allow_empty=True)
        _ = git("switch", "-q", "main")
        _ = commit_repository(repository, "Cargo main progress", allow_empty=True)
        _ = git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "cherry-pick", checkpoint)
        _ = git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertFalse(waits_on.on_main(repository, checkpoint))
        self.assertTrue(waits_on.on_main(repository, base))
        self.assertFalse(waits_on.on_main(self.root, base))
        doc = repository / "cargo-production.md"
        _ = doc.write_text("# Production\n- **Merge branch:** main\n")
        owner = fixture_member("showrunner", name="cargo-liner", doc=staff.LiveDoc("natedev", doc))
        members: list[staff.StaffRow] = []
        for name in ("handler", "port"):
            tree = self.root / name
            _ = git("worktree", "add", "--detach", str(tree))
            members.append(fixture_member("unit", name=name, parent=owner.id,
                                          worktree=staff.PresentWorktree(remote.local_machine(), tree)))
        idle_tree = self.root / "idle"
        _ = git("worktree", "add", "--detach", str(idle_tree))
        idle = fixture_member("unit", name="idle", parent=owner.id,
                              worktree=staff.PresentWorktree(remote.local_machine(), idle_tree))
        with land_queue.edited() as items:
            items.clear()
        land_queue.add("cargo-liner pending", batch="", commits=[pending], first=False, before=None)
        idle_units = [unit(member.name, live(member.name)) for member in (*members, idle)]
        with (land_runs.landing([carrier], ["cargo-liner carrier"]),
              patch.object(subprocess, "run", wraps=subprocess.run) as processes):
            _ = unit_phases.table(idle_units, {}, repository=repository, census_read=tiles())
        git_commands = [call.args[0] for call in processes.call_args_list if call.args[0][0] == "git"]
        self.assertEqual(len(git_commands), 4, git_commands)

        for member in members:
            _ = self.write_run(member, member.name, [("merged", "Merged work"), ("copied", "Copied work"),
                                                    ("open-merged", "Open merged work"), ("open-copied", "Open copied work"),
                                                    ("pending", "Pending work")],
                [event for phase, commit in (("merged", base), ("copied", checkpoint), ("open-merged", base),
                                            ("open-copied", checkpoint), ("pending", pending))
                 for event in (self.phase_event("checkpoint", phase, checkpoint_commit=commit),
                               self.phase_event("phase_finished", phase, status="completed"))
                 if event["event_type"] == "checkpoint" or not phase.startswith("open-")])
            _ = self.queue(member, unit_queue.QueuedItem("follow: Review delivery", base))
        foreign = self.root / "aws"
        foreign.mkdir()
        _ = subprocess.run(["git", "init", "-q", "-b", "main", str(foreign)], check=True, capture_output=True)
        foreign_commit = commit_repository(foreign, "AWS spend tool", allow_empty=True)
        foreign_other = commit_repository(foreign, "AWS remote spend tool", allow_empty=True)
        foreign_new = commit_repository(foreign, "AWS new spend tool", allow_empty=True)
        _ = subprocess.run(["git", "-C", str(foreign), "update-ref", "refs/remotes/origin/main", "HEAD"],
                           check=True, capture_output=True)
        foreign_doc = foreign / "aws-production.md"
        _ = foreign_doc.write_text("# Production\n- **Merge branch:** main\n")
        foreign_owner = fixture_member("showrunner", name="aws-owner", doc=staff.LiveDoc("natedev", foreign_doc))
        targets = [fixture_member("unit", name=name, parent=owner.id,
                                  worktree=staff.PresentWorktree(machine, self.root / f"{name}-worktree"))
                   for name, machine in (("aws", remote.local_machine()), ("aws-other", "fixture-remote"),
                                         ("unknown", remote.local_machine()), ("unknown-remote", "fixture-remote"))]
        for target, commit in zip(targets[:2], (foreign_commit, foreign_other)):
            land_runs.record_result(commit=commit, production=foreign_owner.name, unit=target.name,
                                    phase="spendtool", landed=False)
        earlier_commit = commit_repository(foreign, "Earlier remote delivery", allow_empty=True)
        land_runs.record_result(commit=earlier_commit, production=foreign_owner.name,
                                unit="unknown-remote", phase="earlier", landed=True)
        cross_repo_tree = self.root / "cross-repo"
        _ = subprocess.run(["git", "-C", str(foreign), "worktree", "add", "--detach", str(cross_repo_tree)],
                           check=True, capture_output=True)
        targets.append(fixture_member("unit", name="cross-repo", parent=owner.id,
                                      worktree=staff.PresentWorktree(remote.local_machine(), cross_repo_tree)))
        for target, commit in zip(targets, (foreign_commit, foreign_other, foreign_new, foreign_new, foreign_new)):
            _ = self.write_run(target, target.name, [("spendtool", "Spend tool")], [
                self.phase_event("checkpoint", "spendtool", checkpoint_commit=commit)])
        plan = self.root / "dependencies.md"
        _ = plan.write_text("# Plan\n### Phase later — Later delivery · status: todo\n"
                            + "Depends on: aws/spendtool, handler/open-copied\n")
        records: dict[str, object] = {member.name: {"plan": str(plan), "phases": [
            {"phase": "later", "title": "Later delivery", "status": "todo"}]} for member in members}
        for member in members:
            _ = self.queue(member, unit_queue.QueuedItem("follow: Review delivery", base),
                unit_queue.QueuedItem("copy: Review copy", "handler/open-copied"),
                unit_queue.QueuedItem("aws: Review AWS", "aws/spendtool"),
                unit_queue.QueuedItem("other: Review other", "aws-other/spendtool"),
                unit_queue.QueuedItem("cross: Review cross-repo delivery", "cross-repo/spendtool"),
                unit_queue.QueuedItem("missing: Review missing checkout", "unknown/spendtool"),
                unit_queue.QueuedItem("remote: Review remote checkout", "unknown-remote/spendtool"))
        listing = live_units.UnitListing([unit(member.name, live(member.name)) for member in (*members, *targets)], ())
        for running in (False, True):
            with self.subTest(running=running):
                with land_queue.edited() as items:
                    items.clear()
                if not running:
                    land_queue.add("cargo-liner carrier", batch="", commits=[carrier], first=False, before=None)
                output = io.StringIO()
                with (land_runs.landing([carrier] if running else [], ["handler carrier"] if running else []),
                      patch.object(live_units, "read_units", return_value=listing),
                      patch.object(unit_phases, "production_records", return_value=records),
                      patch.object(unit_phases, "send_anomalies"),
                      patch.object(land_queue, "land_view", wraps=land_queue.land_view) as lands,
                      patch.object(waits_on, "landed_phases", wraps=waits_on.landed_phases) as merges,
                      patch.object(waits_on, "main_commit_identities", wraps=waits_on.main_commit_identities) as identities,
                      patch.object(waits_on, "copied_on_main", wraps=waits_on.copied_on_main) as copies,
                      patch.object(unit_phases, "phase_dependency", wraps=unit_phases.phase_dependency) as dependencies,
                      patch.object(unit_phases, "read_production", wraps=read_production) as sources,
                      patch.object(plan_history, "read_run_history", wraps=plan_history.read_run_history) as run_reads,
                      contextlib.redirect_stdout(output)):
                    self.assertEqual(unit_phases.main(["--production", owner.name], columns=1000), 0)
                for member in members:
                    rows = detail_rows(output.getvalue(), member.name)
                    work = [row.work for row in rows]
                    self.assertNotIn("Merged work (merged)", work)
                    self.assertNotIn("Copied work (copied)", work)
                    self.assertNotIn("Open merged work (open-merged)", work)
                    self.assertNotIn("Open copied work (open-copied)", work)
                    expected = "cargo-liner merges it now" if running else "1st in cargo-liner's merge line"
                    self.assertTrue(any(row.work == "Pending work (pending)" and row.state == expected for row in rows), rows)
                    self.assertIn(("Next", "Review delivery (follow)", "Ready"), rows)
                    for work in ("Review copy (copy)", "Review AWS (aws)", "Review other (other)",
                                 "Review cross-repo delivery (cross)"):
                        self.assertTrue(any(row.work == work and row.state == "Ready" for row in rows), rows)
                    self.assertTrue(any(row.work == "Later delivery (later)" and row.state == "Not started"
                                        for row in rows), rows)
                    for work in ("Review missing checkout (missing)", "Review remote checkout (remote)"):
                        self.assertTrue(any(row.work == work and row.state.endswith("merge evidence unavailable")
                                            for row in rows), rows)
                for target in targets:
                    rows = detail_rows(output.getvalue(), target.name)
                    if target.name.startswith("unknown"):
                        self.assertTrue(any(row.work == "Spend tool (spendtool)"
                                            and row.state.endswith("merge evidence unavailable") for row in rows), rows)
                        heading = next(line for line in output.getvalue().splitlines() if line.startswith(f"**{target.name}**"))
                        self.assertTrue(heading.endswith("— unknown"), heading)
                    else:
                        self.assertNotIn("Spend tool (spendtool)", [row.work for row in rows])
                self.assertNotIn("not in cargo-liner's merge line", output.getvalue())
                for reads in (lands, merges, identities):
                    self.assertCountEqual([call.args[0] for call in reads.call_args_list], [repository, foreign])
                self.assertEqual([call.args[0] for call in sources.call_args_list], [owner.name, foreign_owner.name])
                self.assertEqual(len(run_reads.call_args_list), 7)
                self.assertEqual(len({call.args[0] for call in run_reads.call_args_list}), 7)
                self.assertEqual(sum(call.args[1] == checkpoint for call in copies.call_args_list), 1)
                self.assertTrue(all(call.args[0] == repository for call in copies.call_args_list))
                self.assertCountEqual([call.args[1] for call in dependencies.call_args_list],
                                      ["open-copied", *["spendtool"] * 5])

        retry = commit_repository(foreign, "Unmerged remote checkpoint", allow_empty=True)
        retry_carrier = commit_repository(foreign, "Carry the remote checkpoint", allow_empty=True)
        remote_member = targets[1]
        land_runs.record_result(commit=retry, production=foreign_owner.name, unit=remote_member.name,
                                phase="spendtool", landed=False, detail="Earlier failure")
        _ = self.write_run(remote_member, remote_member.name, [("spendtool", "Spend tool")], [
            self.phase_event("checkpoint", "spendtool", checkpoint_commit=retry)])
        retry_units = [unit(member.name, live(member.name)) for member in (members[0], remote_member)]
        for running, merge_state, dependency_state in (
            (False, "1st in aws-owner's merge line", "merges with aws-owner retry; 1st in the merge line"),
            (True, "aws-owner merges it now", "merging now"),
        ):
            with self.subTest(remote_retry_running=running):
                with land_queue.edited() as items:
                    items.clear()
                if running:
                    with land_runs.landing([retry_carrier], ["aws-owner retry"]):
                        rendered = table_of(retry_units, {}, repository)
                else:
                    land_queue.add("aws-owner retry", batch="", commits=[retry_carrier], first=False, before=None)
                    rendered = table_of(retry_units, {}, repository)
                self.assertIn(("Now", "Spend tool (spendtool)", merge_state), detail_rows(rendered, remote_member.name))
                self.assertTrue(any(row.work == "Review other (other)" and row.state.endswith(dependency_state)
                                    for row in detail_rows(rendered, members[0].name)), rendered)

        with self.subTest(remote_checkpoint="landed in an earlier run"):
            _ = subprocess.run(["git", "-C", str(foreign), "update-ref", "refs/remotes/origin/main", retry_carrier],
                               check=True, capture_output=True)
            self.assertTrue(waits_on.on_main(foreign, retry))
            before = table_of(retry_units, {}, repository)
            _ = self.write_run(remote_member, "remote-next-run", [("later", "Later work")], started=200)
            after = table_of(retry_units, {}, repository)
            for rendered in (before, after):
                states = [row.state for row in detail_rows(rendered, members[0].name)
                          if row.work == "Review other (other)"]
                self.assertEqual(states, ["Ready"])

    def test_remote_dependency_keeps_merge_subject_evidence_after_the_next_run(self) -> None:
        dependent = self.member("dependent")
        _ = self.repository()
        remote_member = fixture_member("unit", name="remote-delivery", parent=dependent.parent,
                                       worktree=staff.PresentWorktree("fixture-remote", self.root / "remote"))
        checkpoint = "a" * 40
        _ = self.write_run(remote_member, "remote-delivery", [("delivery", "Delivery")], [
            self.phase_event("checkpoint", "delivery", checkpoint_commit=checkpoint)])
        _ = self.queue(dependent, unit_queue.QueuedItem("Review delivery", "remote-delivery/delivery"))
        subjects = {(remote_member.name, "delivery"): waits_on.PhaseMerge("b" * 40, 200, checkpoint[:9])}
        with patch.object(waits_on, "landed_phases", return_value=subjects):
            for run in ("delivery", "later"):
                with self.subTest(run=run):
                    if run == "later":
                        _ = self.write_run(remote_member, "remote-next-run", [("later", "Later work")], started=300)
                    rendered = self.blocks([dependent, remote_member], {})
                    self.assertIn(("Next", "Review delivery", "Ready"), detail_rows(rendered, dependent.name))
                    self.assertNotIn("Delivery (delivery)", [row.work for row in detail_rows(rendered, remote_member.name)])

    def test_finished_phases_stay_visible_when_merge_records_name_other_hashes(self) -> None:
        member = self.member("finished")
        _ = self.repository()
        _ = self.git("switch", "-q", "-c", "checkpoint")
        checkpoint = commit_repository(self.root, "Recorded checkpoint", allow_empty=True)
        _ = self.git("switch", "-q", "main")
        for phase in ("subject", "failed", "misleading"):
            _ = self.git("switch", "-q", "-c", phase)
            published = commit_repository(self.root, "Published delivery", allow_empty=True)
            _ = self.git("switch", "-q", "main")
            title = f"Merge finished phase {phase} ({published[:9]}) into sdlc"
            if phase == "misleading":
                title = "Revert " + title
            _ = self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "merge", "-q", "--no-ff",
                         "-m", title, phase)
        _ = self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertFalse(waits_on.on_main(self.root, checkpoint))
        phases = [(phase, phase.capitalize() + " delivery") for phase in ("subject", "failed", "result", "waiting", "misleading")]
        tail = [event for phase, _ in phases for event in (
            self.phase_event("checkpoint", phase, checkpoint_commit=checkpoint, timestamp_epoch=1_794_761_400),
            self.phase_event("phase_finished", phase, status="completed"))]
        path = self.write_run(member, "merged-other-hashes", phases, tail)
        other = self.member("outside")
        other_path = self.write_run(other, "unmerged-other-unit", [("subject", "Other delivery")], [
            self.phase_event("checkpoint", "subject", checkpoint_commit=checkpoint),
            self.phase_event("phase_finished", "subject", status="completed")])
        failed: land_runs.LandResult = {"commit": "a" * 40, "production": "sdlc", "unit": "finished", "phase": "failed",
            "landed": False, "step": "tests", "state": "failed", "detail": "old merge failure", "time": "2026-11-15T17:50:00+00:00"}
        landed: land_runs.LandResult = {**failed, "commit": "b" * 40, "phase": "result", "landed": True}
        newer_failure: land_runs.LandResult = {**failed, "commit": "c" * 40, "phase": "result", "time": "2026-11-15T17:55:00+00:00"}
        view = land_queue.LandView({}, {}, {row["commit"]: row for row in (failed, landed, newer_failure)}, frozenset(), {})
        with (patch.object(land_queue, "land_view", return_value=view),
              patch.object(waits_on, "landed_phases", wraps=waits_on.landed_phases) as subjects,
              patch.object(waits_on, "landed_phase", wraps=waits_on.landed_phase) as individual,
              patch.object(waits_on, "on_main", wraps=waits_on.on_main) as ancestry,
              patch.object(plan_history, "read_run_history", wraps=plan_history.read_run_history) as reads):
            rendered = self.blocks([member, other], {})
        work = [row.work for row in detail_rows(rendered, member.name)]
        for phase, title in phases:
            self.assertIn(f"{title} ({phase})", work)
        self.assertIn("Other delivery (subject)", [row.work for row in detail_rows(rendered, other.name)])
        self.assertNotIn("old merge failure", rendered)
        self.assertEqual(subjects.call_count, 1)
        self.assertEqual(individual.call_count, 0)
        self.assertEqual(ancestry.call_count, 1)
        self.assertCountEqual([call.args[0] for call in reads.call_args_list], [path, other_path])

    def test_earlier_merges_do_not_hide_a_later_finished_attempt(self) -> None:
        member = self.member("finished")
        dependent = self.member("dependent")
        _ = self.repository()
        _ = self.git("switch", "-q", "-c", "checkpoint")
        checkpoint = commit_repository(self.root, "Later checkpoint", allow_empty=True)
        _ = self.git("switch", "-q", "main")
        _ = self.git("switch", "-q", "-c", "published")
        published = commit_repository(self.root, "Earlier delivery", allow_empty=True)
        _ = self.git("switch", "-q", "main")
        merge_date = "2026-11-15T18:00:00+00:00"
        merge_at = datetime.fromisoformat(merge_date).timestamp()
        with patch.dict(os.environ, {"GIT_COMMITTER_DATE": merge_date}):
            _ = self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "merge", "-q", "--no-ff",
                         "-m", f"Merge finished phase subject ({published[:9]}) into sdlc", "published")
        _ = self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        landed: land_runs.LandResult = {"commit": published, "production": "sdlc", "unit": member.name,
            "phase": "result", "landed": True, "step": "push", "state": "done", "detail": "", "time": merge_date}
        for evidence in ("subject", "result"):
            _ = self.queue(dependent, unit_queue.QueuedItem("Review delivery", f"finished/{evidence}"))
            for offset in (-1, 0, 1, unit_phases.CheckpointTimeUnrecorded()):
                with self.subTest(evidence=evidence, checkpoint_offset=offset):
                    checkpoint_time: dict[str, object] = ({} if isinstance(offset, unit_phases.CheckpointTimeUnrecorded)
                                                          else {"timestamp_epoch": merge_at + offset})
                    old_failure: land_runs.LandResult = {**landed, "commit": "f" * 40, "phase": evidence,
                        "landed": False, "detail": "old failed attempt", "time": "2026-11-15T17:50:00+00:00"}
                    results = {old_failure["commit"]: old_failure}
                    if evidence == "result":
                        results[landed["commit"]] = landed
                    view = land_queue.LandView({}, {checkpoint: land_queue.Place(2, "sdlc pending", f"finished {evidence}")},
                                               results, frozenset(), {})
                    path = self.write_run(member, "latest-attempt", [(evidence, "Delivery")], [
                        self.phase_event("checkpoint", evidence, checkpoint_commit=published, timestamp_epoch=merge_at - 600),
                        self.phase_event("phase_finished", evidence, status="completed"),
                        self.phase_event("phase_started", evidence, phase_instance_id="new-attempt", phase_title="Delivery"),
                        self.phase_event("checkpoint", evidence, phase_instance_id="new-attempt",
                                         checkpoint_commit=checkpoint, **checkpoint_time),
                        self.phase_event("phase_finished", evidence, phase_instance_id="new-attempt", status="completed")])
                    with (patch.object(land_queue, "land_view", return_value=view),
                          patch.object(waits_on, "landed_phases", wraps=waits_on.landed_phases) as subjects,
                          patch.object(plan_history, "read_run_history", wraps=plan_history.read_run_history) as reads):
                        rendered = self.blocks([member, dependent], {})
                    rows = detail_rows(rendered, member.name)
                    current = ("Now", f"Delivery ({evidence})", "2nd in sdlc's merge line")
                    self.assertIn(current, rows)
                    self.assertIn(("Now", "Review delivery", f"After finished phase {evidence}; 2nd in the merge line"),
                                  detail_rows(rendered, dependent.name))
                    self.assertIn("**finished** — waiting to merge", rendered)
                    self.assertNotIn("old failed attempt", rendered)
                    self.assertEqual(subjects.call_count, 1)
                    self.assertEqual([call.args[0] for call in reads.call_args_list], [path])
            with self.subTest(evidence=evidence, attempt="next run"):
                _ = self.write_run(member, "next-run", [("later", "Later work")], started=merge_at + 600)
                results = {published: landed} if evidence == "result" else {}
                view = land_queue.LandView({}, {}, results, frozenset(), {})
                with patch.object(land_queue, "land_view", return_value=view):
                    rendered = self.blocks([member, dependent], {})
                    self.assertIn(("Now", "Review delivery", f"After finished phase {evidence}; not in the merge line"),
                                  detail_rows(rendered, dependent.name))
                    _ = self.write_run(member, "latest-attempt", [(evidence, "Delivery")], [
                        self.phase_event("checkpoint", evidence, checkpoint_commit=published),
                        self.phase_event("phase_finished", evidence, status="completed")])
                    _ = staff.set_run(member.id, staff.OpenRun(self.root / "runs/next-run"))
                    rendered = self.blocks([member, dependent], {})
                self.assertIn(("Next", "Review delivery", "Ready"), detail_rows(rendered, dependent.name))

        for fault in ("read after discovery", "unreadable at discovery", "malformed phase start"):
            with self.subTest(evidence="result", fault=fault):
                path = self.write_run(member, "unreadable-retry", [("result", "Retry delivery")], [
                    self.phase_event("checkpoint", "result", checkpoint_commit=checkpoint)], started=merge_at + 1200)
                starts = plan_history.run_starts()
                if fault == "malformed phase start":
                    header, _, checkpoint_row = path.read_text().splitlines()
                    _ = path.write_text(header + '\n{"event_type":"phase_started"\n' + checkpoint_row + "\n")
                else:
                    path.unlink()
                view = land_queue.LandView({}, {}, {published: landed}, frozenset(), {})
                discovery = (patch.object(plan_history, "run_starts", return_value=starts)
                             if fault == "read after discovery" else contextlib.nullcontext())
                with discovery, patch.object(land_queue, "land_view", return_value=view):
                    rendered = self.blocks([dependent], {})
                self.assertIn(("Next", "Review delivery", "After finished phase result; merge evidence unavailable"),
                              detail_rows(rendered, dependent.name))

    def test_undated_checkpoints_require_the_merged_checkpoint_hash(self) -> None:
        member = self.member("finished")
        dependent = self.member("dependent")
        _ = self.queue(dependent, unit_queue.QueuedItem("Review delivery", "finished/delivery"))
        _ = self.repository()
        checkpoint = "a" * 40
        _ = self.write_run(member, "undated-checkpoint", [("delivery", "Delivery")], [
            self.phase_event("checkpoint", "delivery", checkpoint_commit=checkpoint),
            self.phase_event("phase_finished", "delivery", status="completed")])
        for evidence in ("subject-prefix", "subject-full", "result-exact", "result-untimed", "result-prefix", "ancestry"):
            with self.subTest(evidence=evidence):
                subjects: dict[tuple[str, str], waits_on.PhaseMerge] = {}
                results: dict[str, land_runs.LandResult] = {}
                if evidence.startswith("subject"):
                    subjects[(member.name, "delivery")] = waits_on.PhaseMerge(
                        "b" * 40, 10, checkpoint[:9] if evidence == "subject-prefix" else checkpoint)
                if evidence.startswith("result"):
                    commit = checkpoint[:9] if evidence == "result-prefix" else checkpoint
                    results[commit] = {"commit": commit, "production": "sdlc", "unit": member.name,
                        "phase": "delivery", "landed": True, "step": "push", "state": "done", "detail": "",
                        "time": "invalid" if evidence == "result-untimed" else "1970-01-01T00:00:10+00:00"}
                view = land_queue.LandView({}, {}, results, frozenset(), {})
                with (patch.object(land_queue, "land_view", return_value=view),
                      patch.object(waits_on, "landed_phases", return_value=subjects),
                      patch.object(waits_on, "on_main", return_value=evidence == "ancestry")):
                    rendered = self.blocks([member, dependent], {})
                rows = detail_rows(rendered, member.name)
                if evidence == "result-prefix":
                    self.assertIn("Delivery (delivery)", [row.work for row in rows])
                    self.assertIn(("Now", "Review delivery", "After finished phase delivery; not in the merge line"),
                                  detail_rows(rendered, dependent.name))
                else:
                    self.assertNotIn("Delivery (delivery)", [row.work for row in rows])
                    self.assertIn(("Next", "Review delivery", "Ready"), detail_rows(rendered, dependent.name))

    def test_invalid_result_times_from_another_unit_do_not_stop_the_board(self) -> None:
        member = self.member("waiting")
        _ = self.repository()
        _ = self.write_run(member, "waiting-checkpoint", [("delivery", "Delivery")], [
            self.phase_event("checkpoint", "delivery", checkpoint_commit="a" * 40),
            self.phase_event("phase_finished", "delivery", status="completed")])
        path = land_runs.results_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        invalid_times: tuple[object, ...] = (None, 42, [], {}, "", "invalid")
        for recorded in invalid_times:
            with self.subTest(recorded=recorded):
                row: dict[str, object] = {"commit": "b" * 40, "production": "sdlc", "unit": "other", "phase": "delivery",
                    "landed": True, "step": "push", "state": "done", "detail": "", "time": recorded}
                _ = path.write_text(json.dumps(row) + "\n")
                self.assertEqual(land_runs.last_results()["b" * 40]["time"], "")
                rendered = self.blocks([member], {})
                self.assertIn(("Now", "Delivery (delivery)",
                    "Checkpoint aaaaaaaaa at time not recorded; not in sdlc's merge line"), detail_rows(rendered, member.name))
                self.assertIn("**waiting** — waiting to merge", rendered)

    def test_late_checkpoint_does_not_clear_the_retry_eta(self) -> None:
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        events = [
            self.phase_event("phase_started", "work"),
            self.phase_event("eta_stated", "work", eta_phase_id="work", eta_at=now + 300),
            self.phase_event("phase_finished", "work", status="stopped"),
            self.phase_event("phase_started", "other"),
            self.phase_event("eta_stated", "other", eta_phase_id="work", eta_at=now + 600),
            self.phase_event("checkpoint", "work", checkpoint_commit="a" * 40),
        ]
        land = land_queue.LandView({}, {}, {}, frozenset(), {})
        pending = unit_phases.pending_eta_cell(events, ("other",), land, unit="eta", now=now, zone=ZoneInfo("UTC"))
        self.assertEqual(pending, "phase work: 18:10")

        events.extend([
            self.phase_event("phase_started", "work", phase_instance_id="retry"),
            self.phase_event("phase_finished", "work", phase_instance_id="retry", status="stopped"),
        ])
        pending = unit_phases.pending_eta_cell(events, ("other",), land, unit="eta", now=now, zone=ZoneInfo("UTC"))
        self.assertEqual(pending, display_cells.NONE)

    def test_late_merge_result_does_not_clear_the_retry_eta(self) -> None:
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        old_commit, retry_commit = "a" * 40, "b" * 40
        stated = now - 120
        events = [
            self.phase_event("phase_started", "work"),
            self.phase_event("phase_finished", "work", status="stopped"),
            self.phase_event("eta_stated", "other", eta_phase_id="work", eta_at=now + 600, timestamp_epoch=stated),
            self.phase_event("checkpoint", "work", checkpoint_commit=old_commit, timestamp_epoch=stated + 10),
        ]
        result: land_runs.LandResult = {"commit": old_commit, "production": "sdlc", "unit": "eta", "phase": "work",
            "landed": True, "step": "push", "state": "done", "detail": "",
            "time": datetime.fromtimestamp(now - 60, UTC).isoformat()}
        land = land_queue.LandView({}, {}, {old_commit: result}, frozenset(), {})
        zone = ZoneInfo("UTC")
        self.assertEqual(unit_phases.pending_eta_cell(events, (), land, unit="eta", now=now, zone=zone),
                         "phase work: 18:10")

        retry = [
            self.phase_event("phase_started", "work", phase_instance_id="retry"),
            self.phase_event("checkpoint", "work", phase_instance_id="retry", checkpoint_commit=retry_commit),
            self.phase_event("eta_stated", "work", phase_instance_id="retry", eta_phase_id="work",
                             eta_at=now + 600, timestamp_epoch=stated),
        ]
        self.assertEqual(unit_phases.pending_eta_cell(events + retry, (), land, unit="eta", now=now, zone=zone),
                         "phase work: 18:10")
        both = land._replace(results={old_commit: result, retry_commit: {**result, "commit": retry_commit}})
        self.assertEqual(unit_phases.pending_eta_cell(events + retry, (), both, unit="eta", now=now, zone=zone),
                         display_cells.NONE)
        retry[1]["checkpoint_commit"] = old_commit
        self.assertEqual(unit_phases.pending_eta_cell(events + retry, (), land, unit="eta", now=now, zone=zone),
                         "phase work: 18:10")

    def test_failed_merge_with_a_short_hash_preserves_the_retry_eta(self) -> None:
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        commit = "0123456789" * 4
        events = [
            self.phase_event("phase_started", "work"),
            self.phase_event("phase_finished", "work", status="stopped"),
            self.phase_event("eta_stated", "other", eta_phase_id="work", eta_at=now + 600, timestamp_epoch=now - 120),
            self.phase_event("checkpoint", "work", checkpoint_commit=commit, timestamp_epoch=now - 90),
        ]
        short = commit[:9]
        result: land_runs.LandResult = {"commit": short, "production": "sdlc", "unit": "eta", "phase": "work",
            "landed": False, "step": "tests", "state": "failed", "detail": "Test failed",
            "time": datetime.fromtimestamp(now - 60, UTC).isoformat()}
        land = land_queue.LandView({}, {}, {short: result}, frozenset(), {})
        self.assertEqual(unit_phases.pending_eta_cell(events, (), land, unit="eta", now=now, zone=ZoneInfo("UTC")),
                         "phase work: 18:10")

    def test_merge_result_clears_eta_without_a_recorded_checkpoint(self) -> None:
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        stated = now - 120
        events = [self.phase_event("eta_stated", "other", eta_phase_id="work", eta_at=now + 600,
                                   timestamp_epoch=stated)]
        commit = "a" * 40
        result: land_runs.LandResult = {"commit": commit, "production": "sdlc", "unit": "eta", "phase": "work",
            "landed": True, "step": "push", "state": "done", "detail": "",
            "time": datetime.fromtimestamp(now - 60, UTC).isoformat()}
        land = land_queue.LandView({}, {}, {commit: result}, frozenset(), {})
        zone = ZoneInfo("UTC")
        for other_result in ({**result, "unit": "other"},
                             {**result, "time": datetime.fromtimestamp(stated, UTC).isoformat()}):
            other_land = land._replace(results={commit: other_result})
            self.assertEqual(unit_phases.pending_eta_cell(events, (), other_land, unit="eta", now=now, zone=zone),
                             "phase work: 18:10")
        self.assertEqual(unit_phases.pending_eta_cell(events, (), land, unit="eta", now=now, zone=zone),
                         display_cells.NONE)

    def test_stopped_finish_clears_eta_without_a_recorded_start(self) -> None:
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        events = [self.phase_event("eta_stated", "other", eta_phase_id="work", eta_at=now + 600)]
        land = land_queue.LandView({}, {}, {}, frozenset(), {})
        zone = ZoneInfo("UTC")
        self.assertEqual(unit_phases.pending_eta_cell(events, (), land, unit="eta", now=now, zone=zone),
                         "phase work: 18:10")

        events.append(self.phase_event("phase_finished", "work", status="stopped"))
        self.assertEqual(unit_phases.pending_eta_cell(events, (), land, unit="eta", now=now, zone=zone),
                         display_cells.NONE)

    def test_eta_uses_the_latest_promise_and_local_calendar_time(self) -> None:
        member = self.member("eta")
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        cases = (("UTC", now + 600, "18:10", "single"),
                 ("America/New_York", now + 600, "13:10", "single"),
                 ("UTC", now + 86400, "2026-11-16 18:00", "single"),
                 ("UTC", now + 600, "18:10", "running"),
                 ("UTC", now - 300, "17:55, late 5m", "running"),
                 ("UTC", now + 600, "18:10", "waiting"))
        for zone, target, expected, tasks in cases:
            with self.subTest(zone=zone, target=target, tasks=tasks):
                tail = [self.phase_event("eta_stated", "work", eta_phase_id="work", eta_at=now - 1000, timestamp_epoch=110),
                        self.phase_event("eta_stated", "work", eta_phase_id="work", eta_at=target, timestamp_epoch=120)]
                workers: tuple[census.CensusWorker, ...] = ()
                if tasks != "single":
                    tail.extend([
                        self.phase_event("pass_started", "work", pass_instance_id="writer", pass_kind="impl", worker_id="writer-id"),
                        self.phase_event("pass_started", "work", pass_instance_id="reviewer", pass_kind="review", worker_id="reviewer-id"),
                        self.phase_event("activity_started", "work", activity_instance_id="report", activity_text="checks the report")])
                    workers = (census_worker("writer", member.id), census_worker("reviewer", member.id))
                if tasks == "waiting":
                    tail.append(self.phase_event("wait_started", "work", pass_instance_id="writer", wait_id="memory",
                        wait_kind="memory", wait_reason="memory admission", wait_started_epoch=now - 120))
                _ = self.write_run(member, "eta", [("work", "Write delivery")], tail)
                rendered = unit_phases.table([unit("eta", live("eta"))], {}, repository=self.root, now=now, zone=ZoneInfo(zone),
                    census_read=tiles(sessions=[session_of(member, "idle")], workers=workers))
                task_lines = [row.state for row in detail_rows(rendered, "eta") if row.work == "Write delivery (work)"]
                self.assertEqual(len(task_lines), 1)
                self.assertIn("ETA " + expected, task_lines[0])
                self.assertEqual(sum(line.count("ETA ") for line in task_lines), 1)
                for line in task_lines[1:]:
                    self.assertNotIn("ETA ", line)
                if tasks == "waiting":
                    self.assertIn("Review worker runs it", task_lines[0])
                    self.assertNotIn("Also", [row.item for row in detail_rows(rendered, "eta")])
                self.assertNotIn(". late", rendered)
                if target >= now:
                    self.assertNotIn("late", rendered)
                self.assertNotIn("no ETA", rendered)

    def test_non_phase_work_and_queued_items_share_the_units_block(self) -> None:
        member = self.member("selection")
        other = self.member("other")
        plan = self.root / "plan.md"
        _ = plan.write_text("# Plan\n### Phase 1 — Planned work · status: todo\n")
        selected_path = self.write_run(member, "selected", [("ad-hoc", "Other work")], plan=plan.name)
        _ = self.write_run(member, "side-review", [("ad-hoc", "Side review")], started=300)
        _ = self.write_run(other, "foreign", [("ad-hoc", "Foreign task")], started=400)
        _ = staff.set_run(member.id, staff.OpenRun(self.root / "runs/selected"))
        _ = self.queue(member, unit_queue.QueuedItem("Review delivery"), unit_queue.QueuedItem("Clean records"))
        with patch.object(plan_history, "read_run_history", wraps=plan_history.read_run_history) as reads:
            rendered = self.blocks([member], {})
        self.assertIn(("Now", "Other work (ad-hoc)", "Director's current step not recorded"),
                      detail_rows(rendered, "selection"))
        self.assertNotIn("Side review", rendered)
        self.assertNotIn("Foreign task", rendered)
        self.assertIn(("Next", "Review delivery", "Ready"), detail_rows(rendered, "selection"))
        self.assertIn(("Later 1", "Clean records", "Ready"), detail_rows(rendered, "selection"))
        self.assertIn(("Later 2", "Planned work (1)", "Not started"), detail_rows(rendered, "selection"))
        self.assertEqual([call.args[0] for call in reads.call_args_list], [selected_path])
        for closed, reopened in ((True, False), (True, True), (False, False)):
            with self.subTest(closed=closed, reopened=reopened):
                tail: list[dict[str, object]] = [{"event_type": "run_finished"}] if closed else []
                if reopened:
                    tail.append({"event_type": "reopened"})
                _ = self.write_run(member, "selected", [("ad-hoc", "Other work")], tail, plan=plan.name)
                rendered = self.blocks([member], {})
                self.assertEqual("Other work (ad-hoc)" in [row.work for row in detail_rows(rendered, "selection")],
                                 not closed or reopened)
                self.assertIn("Review delivery", rendered)

        finished = datetime(2026, 11, 15, 17, 49, tzinfo=UTC).timestamp()
        _ = self.write_run(member, "selected", [("review", "Read the merge result")], [
            self.phase_event("activity_started", "review", activity_instance_id="merge-step",
                             activity_text="acctland: merge origin/main"),
            self.phase_event("activity_finished", "review", activity_instance_id="merge-step",
                             timestamp_epoch=finished),
        ])
        _ = self.queue(member, unit_queue.QueuedItem("acctland: Merge the Accounts page"),
                       unit_queue.QueuedItem("acctcolor: Add account colors"))
        rendered = self.blocks([member], {})
        rows = detail_rows(rendered, member.name)
        self.assertIn(("Next", "Not recorded", "The queue still lists acctland, which finished at 17:49; "
                       + "the director must clear it"), rows)
        self.assertIn(("Later", "Add account colors (acctcolor)", "Ready"), rows)
        self.assertNotIn("has not started", rendered)

    def test_queued_combines_outside_work_with_only_waiting_plan_phases(self) -> None:
        member = self.member("next")
        plan = self.root / "plan.md"
        waiting = "the workers-back notice, then at least twenty eligible phases " + "with full details " * 12
        _ = plan.write_text("# Plan\n### Phase 1 — Current work · status: todo\n"
            + "### Phase 2 — Later work · status: todo\n**Depends on:** 1\n"
            + "### Phase 3 — Last work · status: todo\n**Waits for:** " + waiting + "\n")
        _ = self.write_run(member, "next", [("1", "Current work")], plan=plan.name)
        base = self.repository()
        dependency = self.member("dependency")
        sent = commit_repository(self.root, "Dependency", allow_empty=True)
        _ = self.git("branch", "pending-branch", sent)
        _ = self.write_run(dependency, "dependency", [("open", "Open work"), ("sent", "Submitted work")], [
            self.phase_event("checkpoint", "sent", checkpoint_commit=sent)])
        with land_queue.edited() as items:
            items.clear()
        _ = self.queue(member, unit_queue.QueuedItem("Review next", "next/future"),
            unit_queue.QueuedItem("Clean records"), unit_queue.QueuedItem("Ready work", base),
            unit_queue.QueuedItem("After submission", "dependency/sent"),
            unit_queue.QueuedItem("After open work", "dependency/open"),
            unit_queue.QueuedItem("After unknown work", "missing-ref"),
            unit_queue.QueuedItem("After branch", "pending-branch"))
        with (patch.object(io, "open", wraps=io.open) as opened,
              patch.object(unit_queue, "read_items", wraps=unit_queue.read_items) as queues,
              patch.object(unit_phases, "phase_dependency", wraps=unit_phases.phase_dependency) as dependencies):
            rendered = self.blocks([member], {})
        rows = detail_rows(rendered, "next")
        self.assertIn(("Next", "Review next", "After future; not started"), rows)
        self.assertIn(("Later 1", "Clean records", "Ready"), rows)
        self.assertIn(("Later 2", "Ready work", "Ready"), rows)
        self.assertIn(("Later 3", "After submission", "After dependency phase sent; not in the merge line"), rows)
        self.assertIn(("Later 4", "After open work", "After dependency phase open; started"), rows)
        self.assertIn(("Later 5", "After unknown work", "After missing-ref; dependency not found locally"), rows)
        self.assertIn(("Later 6", "After branch", "After branch pending-branch; not on main yet"), rows)
        self.assertIn(("Later 7", "Later work (2)", "After phase 1; started"), rows)
        self.assertIn(("Later 8", "Last work (3)", "Waits for " + waiting.strip()), rows)
        self.assertNotIn("Then 3", rendered)
        self.assertEqual([row.work for row in rows if row.item.startswith("Later")][-2:],
                         ["Later work (2)", "Last work (3)"])
        self.assertEqual(queues.call_count, 1)
        self.assertEqual(dependencies.call_count, 4)
        self.assertEqual(sum(call.args[0] == plan for call in opened.call_args_list), 1)

        for submitted, blocked_first, bucket in (
                (False, False, "unknown"), (False, True, "waiting on other work"),
                (True, False, "waiting to merge"), (True, True, "waiting to merge")):
            with self.subTest(submitted=submitted, blocked_first=blocked_first):
                tail = [self.phase_event("checkpoint", "1", checkpoint_commit=sent)] if submitted else []
                _ = self.write_run(member, "next", [("1", "Current work")], tail, plan=plan.name)
                ready = unit_queue.QueuedItem("Clean records")
                blocked = unit_queue.QueuedItem("Review next", "next/future")
                pending = (blocked, ready) if blocked_first else (ready, blocked)
                _ = self.queue(member,
                    unit_queue.QueuedItem("1: Continue current work", "started-only/future"), *pending,
                    unit_queue.QueuedItem("Review 1: preserve this text"),
                    unit_queue.QueuedItem("10: Preserve this different id"))
                with (patch.object(unit_queue, "read_items", wraps=unit_queue.read_items) as queues,
                      patch.object(unit_phases, "phase_dependency", wraps=unit_phases.phase_dependency) as dependencies):
                    rendered = self.blocks([member], {})
                self.assertNotIn("Continue current work", rendered)
                self.assertNotIn("started-only/future", rendered)
                rows = detail_rows(rendered, "next")
                queued = [row for row in rows if row.work not in ("Later work (2)", "Last work (3)")
                          and row.item.split()[0] in ("Next", "Later")]
                self.assertEqual(queued, [
                    ("Next", "Review next", "After future; not started"), ("Later 1", "Clean records", "Ready"),
                    ("Later 2", "Preserve this text (Review 1)", "Ready"),
                    ("Later 3", "Preserve this different id (10)", "Ready")] if blocked_first else [
                    ("Next", "Clean records", "Ready"), ("Later 1", "Review next", "After future; not started"),
                    ("Later 2", "Preserve this text (Review 1)", "Ready"),
                    ("Later 3", "Preserve this different id (10)", "Ready")])
                self.assertIn("**next** — " + bucket, rendered)
                if submitted:
                    self.assertIn("Current work (1)", [row.work for row in rows if row.item == "Now"])
                self.assertIn("Later work (2)", [row.work for row in rows if row.item.startswith("Later")])
                self.assertEqual(queues.call_count, 1)
                self.assertEqual([call.args[1] for call in dependencies.call_args_list], ["future", "1"])

        _ = self.write_run(member, "next", [("1", "Current work"), ("2", "Later work"), ("3", "Last work")],
                           plan=plan.name)
        _ = self.queue(member, unit_queue.QueuedItem("1: Continue current work"))
        rendered = self.blocks([member], {})
        self.assertIn(("Next", "Not recorded", "The director has not chosen the next task"), detail_rows(rendered, "next"))
        self.assertNotIn("Continue current work", rendered)

        dependency_path = self.write_run(dependency, "dependency", [("22", "Submitted delivery")], [
            self.phase_event("checkpoint", "22", checkpoint_commit=sent),
            {"event_type": "wait_started", "wait_scope": "unit", "target_work": "22", "wait_id": "hold",
             "wait_by": "sdlc", "wait_reason": "the user approves board-reasons", "wait_kind": "WaitingForUser",
             "wait_started_epoch": datetime(2026, 11, 15, 17, 50, tzinfo=UTC).timestamp(),
             "wait_attribution": {"state": "UnitTarget"}}])
        member_path = self.write_run(member, "next", [])
        _ = self.queue(member, unit_queue.QueuedItem("Merge delivery", "dependency/22"),
                       unit_queue.QueuedItem("Read delivery", "dependency/22"))
        with (patch.object(plan_history, "read_run_history", wraps=plan_history.read_run_history) as reads,
              patch.object(unit_phases, "phase_dependency", wraps=unit_phases.phase_dependency) as dependencies):
            rendered = self.blocks([dependency, member], {})
        self.assertIn("**next** — waiting on other work", rendered)
        approval = "Sdlc keeps it waiting until the user approves board-reasons; since 17:50"
        self.assertIn(("Now", "Merge delivery", approval), detail_rows(rendered, "next"))
        self.assertIn(("Next", "Read delivery", approval), detail_rows(rendered, "next"))
        self.assertCountEqual([call.args[0] for call in reads.call_args_list], [dependency_path, member_path])
        self.assertEqual(dependencies.call_count, 1)

        handler = self.member("handler")
        _ = self.write_run(handler, "handler", [("23", "Check the handler")])
        for reference, expected in (("next/41", "After phase 41; not started"),
                                    ("next/acctcolor", "After acctcolor; not started"),
                                    ("handler/23", "After handler phase 23; started"),
                                    ("handler/24", "After handler phase 24; not started")):
            with self.subTest(reference=reference):
                _ = self.queue(member, unit_queue.QueuedItem("Read delivery", reference))
                rendered = self.blocks([member], {})
                self.assertIn(("Now", "Read delivery", expected), detail_rows(rendered, "next"))

    def test_queue_and_plan_dependencies_share_short_states_without_external_titles(self) -> None:
        member = self.member("next")
        handler = self.member("handler")
        _ = self.repository()
        plan = self.root / "plan.md"
        _ = plan.write_text("# Plan\n")
        member_path = self.write_run(member, "next", [("41", "Current work")], plan=plan.name)
        handler_path = self.write_run(handler, "handler", [("23", "An external title that the dependency must omit")])
        _ = self.queue(member, unit_queue.QueuedItem("Review the current work", "next/41"),
                       unit_queue.QueuedItem("Check the colors", "next/acctcolor"),
                       unit_queue.QueuedItem("Check the handler", "handler/23"))
        record: dict[str, object] = {"plan": str(plan), "phases": [
            {"phase": "41", "title": "Current work", "status": "running"},
            {"phase": "acctcolor", "title": "Add colors", "status": "todo"},
            {"phase": "42", "title": "Release the changes", "status": "todo"},
            {"phase": "43", "title": "Publish the report", "status": "todo"}]}
        details: list[plan_history.PlanPhase] = [
            {"id": "41", "title": "Current work", "done": False},
            {"id": "acctcolor", "title": "Add colors", "done": False},
            {"id": "42", "title": "Release the changes", "done": False,
             "depends_on": ("41", "next/acctcolor", "handler/23")},
            {"id": "43", "title": "Publish the report", "done": False, "depends_on": ("handler/23",)}]
        with (patch.object(plan_history, "plan_phases", return_value=details) as plans,
              patch.object(plan_history, "read_run_history", wraps=plan_history.read_run_history) as reads,
              patch.object(unit_phases, "phase_dependency", wraps=unit_phases.phase_dependency) as dependencies):
            rendered = self.blocks([member], {"next": record})
        rows = detail_rows(rendered, "next")
        self.assertIn(("Next", "Review the current work", "After phase 41; started"), rows)
        self.assertIn(("Later 1", "Check the colors", "After acctcolor; not started"), rows)
        self.assertIn(("Later 2", "Check the handler", "After handler phase 23; started"), rows)
        self.assertIn(("Later 4", "Release the changes (42)",
                       "After phase 41; started; after acctcolor; not started; after handler phase 23; started"), rows)
        self.assertIn(("Later 5", "Publish the report (43)", "After handler phase 23; started"), rows)
        self.assertNotIn("An external title", rendered)
        self.assertNotIn("Waits for", rendered)
        self.assertCountEqual([call.args[0] for call in reads.call_args_list], [member_path, handler_path])
        self.assertEqual([call.args[1] for call in dependencies.call_args_list], ["41", "acctcolor", "23"])
        self.assertEqual(plans.call_count, 1)

    def test_plan_waits_control_the_unit_with_no_current_task(self) -> None:
        member = self.member("waiting")
        plan = self.root / "plan.md"
        for metadata, explanation in (("**Waits for:** the workers-back notice", "Waits for the workers-back notice"),
                                      ("**Waits for:** twenty eligible phases (the workers-back notice is met: workers are present)",
                                       "Waits for twenty eligible phases"),
                                      ("**Waits for:** twenty eligible phases (from two units)",
                                       "Waits for twenty eligible phases (from two units)"),
                                      ("**Depends on:** 1", "After phase 1; not started"),
                                      ("**Depends on:** 41", "After phase 41; not started"),
                                      ("**Depends on:** acctcolor", "After acctcolor; not started")):
            with self.subTest(metadata=metadata):
                _ = plan.write_text("# Plan\n### Phase 1 — First work · status: todo\n"
                    + "### Phase 2 — Next work · status: todo\n" + metadata + "\n")
                _ = self.write_run(member, "waiting", [], plan=plan.name)
                record: dict[str, object] = {"plan": str(plan), "phases": [
                    {"phase": "1", "title": "First work", "status": "running"},
                    {"phase": "2", "title": "Next work", "status": "todo"}]}
                details: list[plan_history.PlanPhase] = [
                    {"id": "1", "title": "First work", "done": False},
                    {"id": "2", "title": "Next work", "done": False, "depends_on": ("acctcolor",)}]
                with (patch.object(plan_history, "plan_phases", return_value=details)
                      if metadata == "**Depends on:** acctcolor" else contextlib.nullcontext()):
                    rendered = self.blocks([member], {"waiting": record})
                self.assertIn("**waiting** — waiting on other work", rendered)
                now, = [row for row in detail_rows(rendered, "waiting") if row[0] == "Now"]
                self.assertEqual(now.work, "Next work (2)")
                self.assertEqual(now.state, explanation)
                self.assertIn(("Next", "Not recorded", "The director has not chosen the next task"),
                              detail_rows(rendered, "waiting"))

    def test_plan_dependencies_share_main_and_hold_checks_with_the_queue(self) -> None:
        member = self.member("local")
        base = self.repository()
        sent = commit_repository(self.root, "Delivery", allow_empty=True)
        plan = self.root / "plan.md"
        _ = plan.write_text("# Plan\n")
        since = datetime(2026, 11, 15, 17, 50, tzinfo=UTC).timestamp()
        approval = "Sdlc keeps it waiting until the user approves delivery; since 17:50"
        for reference in ("1", "local/1"):
            for state in ("main", "held", "done"):
                with self.subTest(reference=reference, state=state):
                    tail = [self.phase_event("checkpoint", "1", checkpoint_commit=sent if state == "held" else base)]
                    if state == "held":
                        tail.append({"event_type": "wait_started", "wait_scope": "unit", "target_work": "1",
                            "wait_id": "approval", "wait_by": "sdlc", "wait_reason": "the user approves delivery",
                            "wait_kind": "WaitingForUser", "wait_started_epoch": since,
                            "wait_attribution": {"state": "UnitTarget"}})
                    if state == "done":
                        tail.append(self.phase_event("phase_finished", "1", status="completed", timestamp_epoch=since))
                    path = self.write_run(member, "local", [("1", "Delivery")], tail, plan=plan.name)
                    _ = self.queue(member, unit_queue.QueuedItem("Review delivery", "" if state == "done" else "local/1"))
                    record: dict[str, object] = {"plan": str(plan), "phases": [
                        {"phase": "1", "title": "Delivery", "status": "done" if state == "done" else "running"},
                        {"phase": "2", "title": "Publish delivery", "status": "todo"}]}
                    details: list[plan_history.PlanPhase] = [
                        {"id": "1", "title": "Delivery", "done": state == "done"},
                        {"id": "2", "title": "Publish delivery", "done": False, "depends_on": (reference,)}]
                    with (patch.object(plan_history, "plan_phases", return_value=details),
                          patch.object(land_queue, "land_view", return_value=land_queue.LandView({}, {}, {}, frozenset(), {})),
                          patch.object(plan_history, "read_run_history", wraps=plan_history.read_run_history) as reads,
                          patch.object(unit_phases, "phase_dependency", wraps=unit_phases.phase_dependency) as dependencies):
                        rendered = self.blocks([member], {"local": record})
                    rows = detail_rows(rendered, "local")
                    self.assertIn(("Next", "Review delivery", approval if state == "held" else "Ready"), rows)
                    self.assertIn(("Later", "Publish delivery (2)", approval if state == "held" else "Not started"), rows)
                    self.assertEqual([call.args[1] for call in dependencies.call_args_list],
                                     [] if state == "done" else ["1"])
                    self.assertEqual([call.args[0] for call in reads.call_args_list], [path])

    def test_first_blocked_pending_task_supplies_now_without_a_repeated_wait(self) -> None:
        member = self.member("waiting")
        plan = self.root / "plan.md"
        for source in ("plan", "queue"):
            for remaining in (0, 1, 2):
                with self.subTest(source=source, remaining=remaining):
                    _ = plan.write_text("# Plan\n### Phase 1 — Wait for delivery · status: todo\n"
                        + "**Waits for:** approval\n"
                        + ("### Phase 2 — Next delivery · status: todo\n" if remaining else "")
                        + ("### Phase 3 — Last delivery · status: todo\n" if remaining == 2 else ""))
                    _ = self.write_run(member, "waiting", [], plan=plan.name if source == "plan" else "")
                    queued = ([unit_queue.QueuedItem("blocked: Wait for delivery", "waiting/future")]
                              + ([unit_queue.QueuedItem("Next delivery")] if remaining else [])
                              + ([unit_queue.QueuedItem("Last delivery")] if remaining == 2 else []))
                    _ = self.queue(member, *(queued if source == "queue" else []))
                    rendered = self.blocks([member], {})
                    rows = detail_rows(rendered, "waiting")
                    wait = "Waits for approval" if source == "plan" else "After future; not started"
                    work = "Wait for delivery (1)" if source == "plan" else "Wait for delivery (blocked)"
                    self.assertEqual(rows[0], DetailRow("Now", work, wait))
                    self.assertEqual(sum(row.state == wait for row in rows), 1)
                    if remaining:
                        self.assertIn(("Next", "Next delivery (2)" if source == "plan" else "Next delivery",
                                       "Not started" if source == "plan" else "Ready"), rows)
                    else:
                        self.assertIn(("Next", "Not recorded", "The director has not chosen the next task"), rows)
                    if remaining == 2:
                        self.assertIn(("Later", "Last delivery (3)" if source == "plan" else "Last delivery",
                                       "Not started" if source == "plan" else "Ready"), rows)

    def test_list_work_shares_one_scan_and_omits_open_phases(self) -> None:
        from scripts.production import list_design, list_records, list_settings, owner_work, queue_order, the_list, unit_queue_map
        from scripts.production.staff_test_support import fixture_list_producer

        keeper = fixture_list_producer().id
        doc = self.root / "production.md"
        owner = fixture_member("showrunner", name="sdlc", doc=staff.LiveDoc("natedev", doc))
        member = fixture_member("unit", name="repair", parent=owner.id,
                                worktree=staff.PresentWorktree("natedev", self.root))
        (self.root / "review").mkdir()
        other = fixture_member("unit", name="review", parent=owner.id,
                               worktree=staff.PresentWorktree("natedev", self.root / "review"))
        _ = (self.root / ".unit.toml").write_text('plan = "plan.md"\nresponsibilities = []\n')
        _ = (self.root / "plan.md").write_text("### Phase 9 — Old plan entry · status: todo\n")
        list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
        _ = self.queue(member, unit_queue.QueuedItem("Old queue entry"))
        for row in (member, other):
            unit_queue_map.save(row.id, ())

        def add(title: str, state: list_records.ItemState) -> list_records.ListItem:
            return the_list.add(keeper, title, owner=member.id, source="nate",
                                changes={"item_type": list_records.ItemType.BUG, "state": state},
                                mockup=list_design.MockupChoice.FIRST)

        opened = add("Repair the window", list_records.ItemState.WORKING)
        working = add("Check the window", list_records.ItemState.WORKING)
        held = add("Check the text", list_records.ItemState.NEW)
        ready = add("Check the color", list_records.ItemState.NEW)
        for item in (held, ready):
            _ = the_list.queue_item(keeper, item.id, top=False, source="nate")
        _ = the_list.update(keeper, held.id, {"marks": frozenset({list_records.ItemMark.PAUSED})}, source="nate")
        design = add("Design the page", list_records.ItemState.NEW)
        _ = self.write_run(member, "repair", [(str(working.number), opened.title)])
        path = self.root / "runs" / "repair" / unit_runs.STATE_FILE
        state = cast(dict[str, object], json.loads(path.read_text()))
        cast(list[dict[str, object]], state["open_phases"])[0]["item"] = opened.id
        _ = path.write_text(json.dumps(state))
        with patch.object(phase_table, "build_plan", wraps=phase_table.build_plan) as build:
            current = unit_phases.production_records(doc)
        build.assert_not_called()
        records: dict[str, object] = {member.name: {"phases": [
            {"phase": "old", "title": "Old plan entry", "status": "todo"}]}}
        with patch.object(the_list, "display_projected_list_records", wraps=the_list.display_projected_list_records) as scan:
            rendered = self.blocks([member, other], records)
        self.assertEqual(scan.call_count, 1)
        rows = detail_rows(rendered, member.name)
        self.assertEqual(sum(opened.title in row.work for row in rows), 1, rendered)
        self.assertEqual([row for row in rows if row.item.startswith(("Next", "Later"))], [
            ("Next", f"{working.id} Check the window", "Working"),
            ("Later 1", f"{held.id} Check the text", "Paused"),
            ("Later 2", f"{ready.id} Check the color", "Ready"),
            ("Later 3", f"{design.id} Design the page", "Take design")])
        self.assertIn("Nothing queued", rendered)
        self.assertNotIn("Old plan entry", rendered)
        self.assertNotIn("Old queue entry", rendered)

        self.assertEqual(self.blocks([member, other], current), rendered)
        order = queue_order.path(other.id)
        order.parent.mkdir(parents=True, exist_ok=True)
        _ = order.write_text("{}")
        errors = io.StringIO()
        with (contextlib.redirect_stderr(errors),
              patch.object(the_list, "display_projected_list_records", wraps=the_list.display_projected_list_records) as scan):
            partial = self.blocks([member, other], current)
        self.assertEqual(scan.call_count, 1)
        self.assertEqual(detail_rows(partial, member.name), rows)
        self.assertIn("Queue unavailable", partial)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn(other.id, errors.getvalue())
        with self.assertRaisesRegex(ValueError, "queue order"):
            _ = owner_work.read(other.id)

    def test_unit_waits_name_the_reason_at_each_target_and_set_the_bucket(self) -> None:
        member = self.member("reasons")
        base = self.repository()
        sent = commit_repository(self.root, "Delivery", allow_empty=True)
        plan = self.root / "plan.md"
        _ = plan.write_text("# Plan\n### Phase 30 — Later delivery · status: todo\n"
                            + "### Phase 31 — Last delivery · status: todo\n")
        started = datetime(2026, 11, 15, 17, 50, tzinfo=UTC).timestamp()
        hold: dict[str, object] = {"event_type": "wait_started", "wait_scope": "unit", "wait_id": "hold",
            "wait_by": "the user", "wait_reason": "the user approves the release", "wait_kind": "WaitingForUser",
            "wait_started_epoch": started, "wait_attribution": {"state": "UnitTarget"}}
        cases = (
            ("sent", "delivery", "Now", "waiting to merge",
             "The user keeps it waiting until the user approves the release; since 17:50"),
            ("done", "delivery", "Now", "waiting to merge",
             "The user keeps it waiting until the user approves the release; since 17:50"),
            ("queue", "acctcolor", "Now", "waiting on other work",
             "The user keeps it waiting until the user approves the release; since 17:50"),
            ("queue later", "acctcolor", "Later", "unknown",
             "The user keeps it waiting until the user approves the release; since 17:50"),
            ("queue text", "acctcolor", "Now", "waiting on other work",
             "The user keeps it waiting until the user approves the release; since 17:50"),
            ("plan", "30", "Now", "waiting on other work",
             "The user keeps it waiting until the user approves the release; since 17:50"),
            ("free", "The release", "Now", "waiting on other work",
             "The user keeps it waiting until the user approves the release; since 17:50"),
            ("working", "The release", "Also", "working",
             "The user keeps it waiting until the user approves the release; since 17:50"))
        for target_state, target, label, bucket, expected in cases:
            with self.subTest(target_state=target_state):
                phases: list[tuple[str, str]] = []
                tail: list[dict[str, object]] = []
                if target_state in ("sent", "done"):
                    phases.append(("delivery", "Completed delivery"))
                    tail.append(self.phase_event("checkpoint", "delivery", checkpoint_commit=sent)
                                if target_state == "sent" else self.phase_event("phase_finished", "delivery",
                                    status="completed", timestamp_epoch=started - 60, phase_elapsed_seconds=60))
                if target_state == "working":
                    phases.append(("work", "Current delivery"))
                    tail.append(self.phase_event("pass_started", "work", pass_instance_id="writer-pass",
                                                 pass_kind="impl", worker_id="writer-id"))
                tail.append({**hold, "target_work": target})
                path = self.write_run(member, "reasons", phases, tail, plan=plan.name if target_state == "plan" else "")
                queued_items: list[unit_queue.QueuedItem] = []
                if target_state == "queue later":
                    queued_items.append(unit_queue.QueuedItem("Ready delivery"))
                if target_state in ("queue", "queue later"):
                    queued_items.extend((unit_queue.QueuedItem("acctcolor: Add account colors"),
                                  unit_queue.QueuedItem("Read the report")))
                if target_state == "queue text":
                    queued_items.append(unit_queue.QueuedItem("Review acctcolor: Add account colors"))
                _ = self.queue(member, *queued_items)
                workers = [census_worker("writer", member.id)] if target_state == "working" else []
                with (patch.object(plan_history, "read_run_history", wraps=plan_history.read_run_history) as reads,
                      patch.object(unit_queue, "read_items", wraps=unit_queue.read_items) as queues):
                    rendered = self.blocks([member], {}, workers=workers)
                self.assertIn(f"**reasons** — {bucket}", rendered)
                rows = detail_rows(rendered, "reasons")
                selected = [row for row in rows if row.item.startswith(label)]
                self.assertEqual(sum(expected in row.state for row in selected), 1)
                self.assertTrue(all(not row.state.endswith(".") for row in rows), rows)
                self.assertEqual([call.args[0] for call in reads.call_args_list], [path])
                self.assertEqual(queues.call_count, 1)
                if target_state in ("queue", "plan"):
                    now_row, = [row for row in rows if row[0] == "Now"]
                    self.assertEqual(now_row[1], "Later delivery (30)" if target_state == "plan" else "Add account colors (acctcolor)")
                    self.assertFalse(now_row.state.startswith("Nothing runs"), now_row)
                    self.assertIn("the user keeps it waiting until the user approves the release", now_row[2].casefold())
                    self.assertNotIn("has not started; reason not recorded", rendered)
                if target_state in ("queue", "queue later"):
                    queue_row, = [row for row in rows if row.work == "Add account colors (acctcolor)"]
                    self.assertEqual(queue_row[2], expected)
                    self.assertIn("Read the report", [row.work for row in rows if row.item.split()[0] in ("Next", "Later")])
                    self.assertIn("Add account colors (acctcolor)", rendered)
                if target_state == "queue later":
                    self.assertIn(("Now", "Not recorded", "Director's current step not recorded"), rows)
                if target_state == "queue text":
                    self.assertIn(("Next", "Add account colors (Review acctcolor)", "Ready"), rows)
                    self.assertIn(("Now", "acctcolor", expected), rows)
                if target_state == "plan":
                    plan_row, = [row for row in rows if row.item == "Now"]
                    self.assertEqual(plan_row[1], "Later delivery (30)")
                    self.assertIn(("Next", "Last delivery (31)", "Not started"), rows)
                if target_state == "working":
                    self.assertIn(("Now", "Current delivery (work)", "Implementation worker runs it"), rows)
                if target_state in ("free", "working"):
                    self.assertIn((label, target, expected), rows)
                if target_state in ("sent", "done"):
                    self.assertIn(("Now", "Completed delivery (delivery)", expected), rows)
                    self.assertNotIn("absent from the merge line; reason not recorded", rendered)

        for merge_state, expected in (
                ("in line", "1st in sdlc's merge line"),
                ("running", "sdlc merges it now"),
                ("failed", "sdlc cannot merge it: release test failed"),
                ("merged", ""), ("on main", "")):
            with self.subTest(merge_state=merge_state):
                with land_queue.edited() as items:
                    items.clear()
                land_runs.results_path().unlink(missing_ok=True)
                commit = base if merge_state == "on main" else sent
                _ = self.write_run(member, "reasons", [("delivery", "Completed delivery")], [
                    self.phase_event("checkpoint", "delivery", checkpoint_commit=commit),
                    {**hold, "target_work": "delivery"}])
                _ = self.queue(member)
                if merge_state == "in line":
                    land_queue.add("reasons delivery", batch="", commits=[commit], first=False, before=None)
                if merge_state in ("failed", "merged"):
                    land_runs.record_result(commit=commit, production="sdlc", unit="reasons", phase="delivery",
                        landed=merge_state == "merged", step="tests", state="failed", detail="release test failed")
                with land_runs.landing([commit] if merge_state == "running" else [], ["reasons delivery"]):
                    rendered = self.blocks([member], {})
                self.assertNotIn("the user approves the release", rendered)
                self.assertNotIn("keeps it from the merge", rendered)
                if expected:
                    self.assertTrue(any(row.work == "Completed delivery (delivery)" and expected in row.state
                                        for row in detail_rows(rendered, "reasons")))

    def test_merge_groups_show_each_title_once_in_current_rows(self) -> None:
        member = self.member("merge")
        base = self.repository()
        first = commit_repository(self.root, "First", allow_empty=True)
        second = commit_repository(self.root, "Second", allow_empty=True)
        carrier = commit_repository(self.root, "Carrier", allow_empty=True)
        phases = [("a", "First work"), ("b", "Second work")]
        tail = [self.phase_event("checkpoint", phase, checkpoint_commit=commit)
                for phase, commit in (("a", first), ("b", second))]
        _ = self.write_run(member, "merge", phases, tail)
        batch = self.root / "batch"
        _ = batch.write_text(f"merge a {first}\nmerge b {second}\nmerge c {carrier}\n")
        for name in ("carried line", "direct line", "carried running", "direct running", "single", "absent", "unused"):
            with self.subTest(merge=name):
                with land_queue.edited() as items:
                    items.clear()
                if name in ("carried line", "direct line"):
                    land_queue.add("other first", batch="", commits=[base], first=False, before=None)
                    land_queue.add("merge c", batch=str(batch) if name == "direct line" else "",
                        commits=[] if name == "direct line" else [carrier], first=False, before=None)
                elif name == "single":
                    land_queue.add("merge a", batch="", commits=[first], first=False, before=None)
                elif name == "unused":
                    land_queue.line_path().unlink(missing_ok=True)
                running = [carrier] if name == "carried running" else [first, second] if name == "direct running" else []
                owners = ["merge c"] if name == "carried running" else ["merge a", "merge b"] if name == "direct running" else []
                with (land_runs.landing(running, owners),
                      patch.object(land_queue, "land_view", wraps=land_queue.land_view) as merges,
                      patch.object(unit_queue, "read_items", wraps=unit_queue.read_items) as queues):
                    rendered = self.blocks([member], {})
                self.assertIn("**merge** — waiting to merge", rendered)
                rows = detail_rows(rendered, "merge")
                self.assertNotIn("Merge", [row.item for row in rows])
                self.assertEqual(sum(row.work == "First work (a)" for row in rows), 1)
                self.assertEqual(sum(row.work == "Second work (b)" for row in rows), 1)
                if name in ("carried line", "direct line"):
                    self.assertIn(("Now", "First work (a)", "2nd in sdlc's merge line"), rows)
                    self.assertTrue(any(row.work == "Second work (b)" and row.state == "Merges with a"
                                        for row in rows))
                elif name == "single":
                    self.assertIn(("Now", "First work (a)", "1st in sdlc's merge line"), rows)
                    self.assertIn(("Also", "Second work (b)", f"Checkpoint {second[:9]} at time not recorded; not in sdlc's merge line"), rows)
                elif name == "absent":
                    for work, commit in (("First work (a)", first), ("Second work (b)", second)):
                        self.assertIn((work, f"Checkpoint {commit[:9]} at time not recorded; not in sdlc's merge line"),
                                      [(row.work, row.state) for row in rows if row.item in ("Now", "Also")])
                elif name == "unused":
                    self.assertIn(("Now", "First work (a)",
                                   f"Checkpoint {first[:9]} at time not recorded; not in sdlc's merge line"), rows)
                else:
                    self.assertEqual(sum("sdlc merges it now" == row.state for row in rows), 1)
                    self.assertTrue(any(row.work == "Second work (b)" and row.state == "Merges with a"
                                        for row in rows))
                self.assertEqual(merges.call_count, 1)
                self.assertEqual(queues.call_count, 1)

        commits = {"40": "4" * 40, "40-shrink": "5" * 40, "40-repair": "6" * 40}
        failed: land_runs.LandResult = {"commit": "7" * 40, "production": "sdlc", "unit": "merge",
            "phase": "40-shrink", "landed": False, "step": "tests", "state": "failed",
            "detail": "older shrink attempt failed", "time": "2026-11-15T17:00:00+00:00"}
        view = land_queue.LandView({}, {commits[phase]: land_queue.Place(2, "sdlc batch", f"merge {phase}")
                                       for phase in ("40-shrink", "40-repair", "40")},
                                  {failed["commit"]: failed}, frozenset(), {})
        phases = [(phase, "Completed delivery" if phase == "40" else phase) for phase in commits]
        tail = [event for phase, commit in commits.items() for event in (
            self.phase_event("checkpoint", phase, checkpoint_commit=commit),
            self.phase_event("phase_finished", phase, status="completed"))]
        _ = self.write_run(member, "merge", phases, tail)
        with patch.object(land_queue, "land_view", return_value=view):
            rendered = self.blocks([member], {})
        self.assertIn(("Now", "Completed delivery (40)", "2nd in sdlc's merge line"), detail_rows(rendered, "merge"))
        self.assertEqual(sum(row.item in ("Now", "Also") for row in detail_rows(rendered, "merge")), 1)
        self.assertNotIn("40-shrink", rendered)
        self.assertNotIn("40-repair", rendered)
        self.assertNotIn("older shrink attempt failed", rendered)

        for open_phase in (False, True):
            with self.subTest(open_phase=open_phase):
                phases = [("sent", "Sent delivery"), *([("open", "Current delivery")] if open_phase else [])]
                _ = self.write_run(member, "merge", phases, [
                    self.phase_event("checkpoint", "sent", checkpoint_commit="8" * 40),
                    self.phase_event("phase_finished", "sent", status="completed")])
                view = land_queue.LandView({}, {"8" * 40: land_queue.Place(4, "sdlc batch", "merge sent")},
                                          {}, frozenset(), {})
                with patch.object(land_queue, "land_view", return_value=view):
                    rendered = self.blocks([member], {})
                rows = detail_rows(rendered, "merge")
                self.assertIn(("Also" if open_phase else "Now", "Sent delivery (sent)",
                               "4th in sdlc's merge line"), rows)
                if open_phase:
                    self.assertIn(("Now", "Current delivery (open)", "Director's current step not recorded"), rows)

    def test_stopped_attempts_disappear_after_later_completed_attempts_in_the_same_scope(self) -> None:
        member = self.member("admin-console")
        stopped = [
            ("unknown-reservation-repair", "Repair accepts a reservation the board no longer knows"),
            ("review-trial-ledgers", "review-trial keeps each phase's findings"),
            ("title-in-bar", "The console top bar is the one page title"),
            ("gate-time-limit", "A gate stops when it runs past its normal time"),
            ("image-pairs", "Before and after images as one pair on the Images page"),
        ]
        answer = ("answer-copy", "A code block in a change card's question or answer has a copy button")
        finished = datetime(2026, 11, 14, 15, 56, tzinfo=UTC).timestamp()
        tail = [self.phase_event("phase_finished", task[0], status="stopped", timestamp_epoch=finished - 86400,
                                 phase_elapsed_seconds=60) for task in stopped]
        tail.extend([
            {"event_type": "phase_started", "phase_id": "gate-time-limit", "phase_title": stopped[3][1],
             "phase_instance_id": "gate-later", "phase_started_at": finished - 60},
            {"event_type": "phase_finished", "phase_id": "gate-time-limit", "phase_instance_id": "gate-later",
             "status": "completed", "timestamp_epoch": finished, "phase_elapsed_seconds": 60},
            {"event_type": "phase_started", "phase_id": "image-pairs", "phase_instance_id": "images-later",
             "phase_title": "image-pairs wait closed (the phases unit owns image-pairs; no work here)",
             "phase_started_at": finished + 60},
            {"event_type": "phase_finished", "phase_id": "image-pairs", "phase_instance_id": "images-later",
             "status": "completed", "timestamp_epoch": finished + 120, "phase_elapsed_seconds": 60},
            {"event_type": "phase_started", "phase_id": "different-id", "phase_instance_id": "unrelated",
             "phase_title": stopped[0][1], "phase_started_at": finished + 180},
            {"event_type": "phase_finished", "phase_id": "different-id", "phase_instance_id": "unrelated",
             "status": "completed", "timestamp_epoch": finished + 240, "phase_elapsed_seconds": 60},
            {"event_type": "phase_started", "phase_id": "title-in-bar", "phase_instance_id": "other-plan",
             "phase_title": stopped[2][1], "plan_doc": "other-plan.md", "phase_started_at": finished + 250},
            {"event_type": "phase_finished", "phase_id": "title-in-bar", "phase_instance_id": "other-plan",
             "plan_doc": "other-plan.md", "status": "completed", "timestamp_epoch": finished + 260,
             "phase_elapsed_seconds": 10},
            self.phase_event("checkpoint", answer[0], checkpoint_commit="c" * 40),
        ])
        path = self.write_run(member, "admin-console", [*stopped, answer], tail, plan="missing-plan.md")
        failed: land_runs.LandResult = {
            "commit": "c" * 40, "production": "sdlc", "unit": member.name, "phase": answer[0],
            "landed": False, "step": "tests", "state": "failed",
            "detail": "chart tests also fail on main; log " + str(self.root / "failed.log"),
            "time": "2026-11-15T17:58:00+00:00",
        }
        merge = land_queue.LandView({}, {}, {"c" * 40: failed}, frozenset(), {})
        with (patch.object(land_queue, "land_view", return_value=merge),
              patch.object(plan_history, "read_run_history", wraps=plan_history.read_run_history) as reads,
              patch.object(unit_queue, "read_items", wraps=unit_queue.read_items) as queues):
            rendered = self.blocks([member], {})
        rows = detail_rows(rendered, member.name)
        self.assertEqual(rows, [
            DetailRow("Now", answer[1] + " (answer-copy)", "sdlc cannot merge it: chart tests also fail on main"),
            DetailRow("Next", "Not recorded", "The director has not chosen the next task"),
            *(DetailRow("Stopped", f"{title} ({phase})", "Stopped; reason not recorded")
              for phase, title in stopped[:3]),
        ])
        self.assertNotIn("Done", [row.item for row in rows])
        for phase, title in stopped[3:]:
            self.assertNotIn(f"{title} ({phase})", [row.work for row in rows])
        self.assertIn("🟨", rendered.split("**admin-console**", 1)[0])
        self.assertIn("⬜", rendered.split("**admin-console**", 1)[0])
        self.assertEqual([call.args[0] for call in reads.call_args_list], [path])
        self.assertEqual(queues.call_count, 1)
        for text in ("Nothing queued", "Nothing runs", "Then ", "| Merge |"):
            self.assertNotIn(text, rendered)
        self.assertNotIn(str(self.root / "failed.log"), rendered)

        tail[0]["reason"] = "The user stopped this attempt"
        tail.extend((
            {"event_type": "phase_started", "phase_id": "gate-time-limit", "phase_instance_id": "gate-new",
             "phase_title": stopped[3][1], "phase_started_at": finished + 300},
            {"event_type": "pass_started", "phase_id": "gate-time-limit", "phase_instance_id": "gate-new",
             "pass_instance_id": "gate-writer", "pass_kind": "impl", "worker_id": "writer-id"},
        ))
        _ = self.write_run(member, "admin-console", [*stopped, answer], tail, plan="missing-plan.md")
        with patch.object(land_queue, "land_view", return_value=merge):
            rendered = self.blocks([member], {}, workers=[census_worker("writer", member.id)])
        rows = detail_rows(rendered, member.name)
        self.assertIn(("Now", stopped[3][1] + " (gate-time-limit)", "Implementation worker runs it"), rows)
        self.assertIn(("Stopped", stopped[0][1] + " (unknown-reservation-repair)",
                       "Stopped; The user stopped this attempt"), rows)
        self.assertTrue(any(row.item.startswith("Also") and row.work == answer[1] + " (answer-copy)"
                            and row.state == "sdlc cannot merge it: chart tests also fail on main" for row in rows))
        self.assertNotIn("Stopped", [row.item for row in rows if row.work == stopped[3][1] + " (gate-time-limit)"])
        self.assertNotIn("Done", [row.item for row in rows])
        self.assertNotIn(stopped[4][1] + " (image-pairs)", [row.work for row in rows])

        with path.open("a") as stream:
            _ = stream.write(json.dumps({
                "event_type": "phase_finished", "phase_id": "gate-time-limit", "phase_instance_id": "gate-new",
                "status": "stopped", "reason": "The user stopped the later attempt",
                "timestamp_epoch": finished + 360, "phase_elapsed_seconds": 60,
            }) + "\n")
        with patch.object(land_queue, "land_view", return_value=merge):
            rendered = self.blocks([member], {})
        rows = detail_rows(rendered, member.name)
        self.assertEqual([row for row in rows if row.item == "Stopped"
                          and row.work == stopped[3][1] + " (gate-time-limit)"], [
            DetailRow("Stopped", stopped[3][1] + " (gate-time-limit)",
                      "Stopped; The user stopped the later attempt"),
        ])

        with path.open("a") as stream:
            for phase in (stopped[0][0], "gate-time-limit"):
                _ = stream.write(json.dumps(self.phase_event(
                    "phase_dropped", phase, reason="The user removed this task")) + "\n")
        with patch.object(land_queue, "land_view", return_value=merge):
            rendered = self.blocks([member], {})
        self.assertEqual([row for row in detail_rows(rendered, member.name) if row.item == "Stopped"], [
            *(DetailRow("Stopped", f"{title} ({phase})", "Stopped; reason not recorded")
              for phase, title in stopped[1:3]),
            DetailRow("Stopped", stopped[3][1] + " (gate-time-limit)",
                      "Stopped; The user stopped the later attempt"),
        ])

        with path.open("a") as stream:
            for event in (
                self.phase_event("phase_finished", answer[0], status="stopped"),
                self.phase_event("phase_dropped", answer[0], reason="The user removed this task"),
                {"event_type": "wait_started", "wait_scope": "unit", "wait_id": "old-hold",
                 "target_work": answer[0], "wait_by": "the user", "wait_reason": "old approval",
                 "wait_kind": "WaitingForUser", "wait_started_epoch": finished + 400},
            ):
                _ = stream.write(json.dumps(event) + "\n")
        dropped_views = (merge, land_queue.LandView({}, {}, {}, frozenset(), {}),
                         land_queue.LandView({"c" * 40: member.name + " " + answer[0]}, {}, {}, frozenset(), {}))
        for dropped_view in dropped_views:
            with (self.subTest(land=dropped_view),
                  patch.object(land_queue, "land_view", return_value=dropped_view),
                  patch.object(plan_history, "read_run_history", wraps=plan_history.read_run_history) as reads):
                rendered = self.blocks([member], {})
            self.assertNotIn(answer[1] + " (answer-copy)", [row.work for row in detail_rows(rendered, member.name)])
            self.assertNotIn("old approval", rendered)
            self.assertNotIn("chart tests also fail", rendered)
            self.assertIn("waiting to merge 0", rendered.splitlines()[0])
            self.assertEqual([call.args[0] for call in reads.call_args_list], [path])

        with path.open("a") as stream:
            for event in (
                {"event_type": "phase_started", "phase_id": answer[0], "phase_instance_id": "answer-later",
                 "phase_title": answer[1], "phase_started_at": finished + 500},
                {"event_type": "checkpoint", "phase_id": answer[0], "phase_instance_id": "answer-later",
                 "checkpoint_commit": "d" * 40},
                {"event_type": "phase_finished", "phase_id": answer[0], "phase_instance_id": "answer-later",
                 "status": "completed", "timestamp_epoch": finished + 560, "phase_elapsed_seconds": 60},
            ):
                _ = stream.write(json.dumps(event) + "\n")
        later_failed: land_runs.LandResult = {**failed, "commit": "d" * 40, "detail": "new failed merge",
                                              "time": "2026-11-15T18:00:00+00:00"}
        later_merge = merge._replace(results={"c" * 40: failed, "d" * 40: later_failed})
        with patch.object(land_queue, "land_view", return_value=later_merge):
            rendered = self.blocks([member], {})
        self.assertIn(("Now", answer[1] + " (answer-copy)", "sdlc cannot merge it: new failed merge"),
                      detail_rows(rendered, member.name))
        self.assertIn("waiting to merge 1", rendered.splitlines()[0])

    def test_summary_counts_units_once_by_the_first_matching_rule(self) -> None:
        _ = self.repository()
        working, merging, waiting, idle, unknown = [self.member(name) for name in
                                                   ("working", "merging", "waiting", "idle", "unknown")]
        now = datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp()
        _ = self.write_run(working, "working", [("work", "Write delivery"), ("sent", "Send delivery")], [
            self.phase_event("pass_started", "work", pass_instance_id="pass", pass_kind="impl", worker_id="writer-id"),
            self.phase_event("checkpoint", "sent", checkpoint_commit="a" * 40)])
        _ = self.write_run(merging, "merging", [("merge", "Merge delivery")], [
            self.phase_event("checkpoint", "merge", checkpoint_commit="b" * 40)])
        _ = self.write_run(waiting, "waiting", [("wait", "Wait for memory")], [
            self.phase_event("wait_started", "wait", wait_id="wait", wait_kind="memory",
                wait_reason="memory admission", wait_started_epoch=now - 120)])
        _ = self.write_run(unknown, "unknown", [("work", "Unexplained work")])
        for row in (working, merging, waiting):
            _ = self.queue(row, unit_queue.QueuedItem("Wait one", "unknown/future"),
                           unit_queue.QueuedItem("Wait two", "unknown/future"))
        members = [unknown, waiting, idle, merging, working]
        with patch.object(unit_phases, "phase_dependency", wraps=unit_phases.phase_dependency) as dependencies:
            rendered = self.blocks(members, {}, workers=[census_worker("writer", working.id)])
        self.assertEqual(rendered.splitlines()[0],
            "working 1 · waiting to merge 1 · waiting on other work 1 · idle 1 · unknown 1 · 5 units")
        buckets = re.findall(r"^\*\*[^\n]+\*\* — (.+)$", rendered, re.MULTILINE)
        self.assertCountEqual(buckets, ["working", "waiting to merge", "waiting on other work", "idle", "unknown"])
        self.assertEqual(sum(map(int, re.findall(r" (\d+)(?: ·|$)", rendered.splitlines()[0].rsplit(" · ", 1)[0]))), len(buckets))
        self.assertEqual(dependencies.call_count, 1)

        for blocked_first in (False, True):
            with self.subTest(blocked_first=blocked_first):
                ready, blocked = unit_queue.QueuedItem("Ready delivery"), unit_queue.QueuedItem("Blocked delivery", "unknown/future")
                _ = self.queue(idle, *(blocked, ready) if blocked_first else (ready, blocked))
                rendered = self.blocks(members, {}, workers=[census_worker("writer", working.id)])
                self.assertEqual(rendered.splitlines()[0],
                    "working 1 · waiting to merge 1 · waiting on other work "
                    + ("2 · idle 0 · unknown 1 · 5 units" if blocked_first else "1 · idle 0 · unknown 2 · 5 units"))
                self.assertIn(("Now", "Blocked delivery" if blocked_first else "Not recorded",
                              "After unknown phase future; not started" if blocked_first
                              else "Director's current step not recorded"),
                              detail_rows(rendered, "idle"))

    def test_paused_exited_busy_and_no_worker_units_keep_their_reasons(self) -> None:
        member = self.member("holds")
        for hold, verb in (("pause", "paused"), ("exit", "stopped")):
            for by, why, expected in (
                    ("showrunner", "review the board", f"showrunner {verb} this unit: review the board; since 17:00"),
                    ("", "review the board", f"The unit is {verb}: review the board; since 17:00"),
                    ("showrunner", "", f"showrunner {verb} this unit: reason not recorded; since 17:00"),
                    ("", "", f"The unit is {verb}: reason not recorded; since 17:00")):
                with self.subTest(hold=hold, by=by, why=why):
                    held = replace(member,
                        paused=staff.Paused("2026-11-15T17:00:00+00:00", by, why)
                               if hold == "pause" else staff.Active(),
                        exited=staff.Exited("2026-11-15T17:00:00+00:00", by, why)
                               if hold == "exit" else staff.Active())
                    snapshot = staff.StaffSnapshot((held,))
                    rendered = unit_phases.table([unit("holds", None)._replace(member=held)], {}, repository=self.root,
                        now=datetime(2026, 11, 15, 18, tzinfo=UTC).timestamp(), zone=ZoneInfo("UTC"),
                        snapshot=snapshot, census_read=LOCAL)
                    self.assertIn("**holds** — idle", rendered)
                    self.assertIn(("Now", "Not recorded", expected), detail_rows(rendered, "holds"))
        rendered = self.blocks([member], {}, statuses=["busy"])
        self.assertIn(("Now", "Nothing to do", "No plan or queued work"),
                      detail_rows(rendered, "holds"))
        from scripts.whoami import quota_state
        with patch.object(quota_state, "no_worker_mode", return_value=True):
            rendered = self.blocks([member], {})
        self.assertIn(("Also", "Not recorded", "Workers cannot start because no-worker mode is on"), detail_rows(rendered, "holds"))

    def test_queue_read_failure_keeps_other_units_and_names_the_missing_fact(self) -> None:
        member, other = self.member("unreadable"), self.member("other")
        path = self.queue(member)
        _ = path.write_text("not json")
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            rendered = self.blocks([member, other], {})
        self.assertIn("**unreadable** — unknown", rendered)
        self.assertIn(("Next", "Not recorded", "Queue unavailable; next task not recorded"), detail_rows(rendered, "unreadable"))
        self.assertNotIn("Nothing to do", [row.work for row in detail_rows(rendered, "unreadable")])
        self.assertIn("**other** — idle", rendered)
        self.assertEqual(len(errors.getvalue().splitlines()), 1)
        self.assertIn(str(path), errors.getvalue())

    def test_plain_table_reads_live_activity_and_staff_holds_even_when_gone(self) -> None:
        owner = fixture_member("showrunner", name="table-owner")
        first = fixture_member("unit", name="first", parent=owner.id)
        second = fixture_member("unit", name="second", parent=owner.id)
        doc = self.root / "status-production.md"
        _ = doc.write_text("# Production\n- **Merge branch:** main\n")
        owner = staff.set_doc(owner.id, staff.LiveDoc("natedev", doc))
        first_session = unit("first", live("first")).session
        assert first_session is not None
        first_claude = first_session.claude
        assert isinstance(first_claude, unit_lookup.LiveClaude)
        every = unit_lookup.LabeledProductions({owner.name: {"first": first_session}},
                                              {owner.name: ("first", "second")})

        def render() -> str:
            return table_of(live_units.units_in(owner.name, every), {}, self.root)

        initial = render()
        self.assertIn("**first** — idle", initial)
        self.assertIn(("Now", "Nothing to do", "No plan or queued work"), detail_rows(initial, "first"))
        _ = staff.pause(second.id, "review the change")
        paused = render()
        self.assertIn("**first** — idle", paused)
        self.assertIn("**second** — idle", paused)
        self.assertTrue(any(item == "Now" and work == "Not recorded" and state.startswith("The unit is paused: review the change; since ")
                            for item, work, state in detail_rows(paused, "second")))
        _ = staff.resume(second.id)
        resumed = render()
        self.assertIn("**second** — idle", resumed)
        self.assertNotIn("The unit is paused", resumed)
        for activity, hold, expected, detached in (("busy", "", "busy", False), ("shell", "", "busy", False),
                ("busy", "pause", "paused", False), ("busy", "exit", "busy", False),
                ("idle", "", "busy", True), ("busy", "", "busy", True),
                ("starting", "", "busy", False), ("starting", "", "busy", True),
                ("starting", "pause", "paused", True), ("starting", "exit", "busy", True)):
            with self.subTest(activity=activity, hold=hold):
                _ = staff.resume(first.id)
                if hold == "pause":
                    _ = staff.pause(first.id, "review")
                elif hold == "exit":
                    _ = staff.exit(first.id, "stop")
                observed = replace(first_session, claude=first_claude._replace(activity=activity))
                report = replace(every, units={owner.name: {"first": observed}})
                snapshot = staff.snapshot()
                with (patch.object(session_state, "running_detached_work", return_value=session_state.RunningDetachedWork(
                          frozenset({first.id}) if detached else frozenset())),
                      patch.object(staff, "snapshot", wraps=staff.snapshot) as staff_read,
                      patch.object(session_state, "classify", wraps=session_state.classify) as states):
                    units = live_units.units_in(owner.name, report)
                    self.assertEqual(units[0].status, expected)
                    staff_read.assert_called_once_with()
                    self.assertEqual(states.call_count, len(units))
        _ = staff.resume(first.id)
        self.assertEqual(staff.by_id(first.id), first)
        codex = unit_lookup.LabeledSession("first", unit_lookup.ClaudeUnknown("no Claude registry record"),
            HerdrPlace("codex", "w1:p1"), process=session_staff.ProvedCodexPaneProcess(41, "codex"),
            identity=unit_lookup.LiveSession(first.current_session))
        for observed, machine, hold, expected in (
                (codex, "natedev", "", "idle"),
                (None, "natedev", "", "exited"),
                (codex, "mac", "", "idle"),
                (None, "mac", "", "exited"),
                (None, "mac", "pause", "paused"),
                (None, "mac", "exit", "exited")):
            with self.subTest(process=observed, machine=machine, hold=hold):
                member = replace(first, worktree=staff.PresentWorktree(machine, self.root),
                    paused=staff.Paused("2026-11-08", "fixture", "pause") if hold == "pause" else staff.Active(),
                    exited=staff.Exited("2026-11-08", "fixture", "exit") if hold == "exit" else staff.Active())
                snapshot = staff.StaffSnapshot((owner, member, second))
                marked: dict[str, unit_lookup.LabeledSession] = {"first": observed} if observed is not None else {}
                listing = unit_lookup.LabeledProductions({owner.name: marked}, {owner.name: ("first", "second")})
                with patch.object(staff, "snapshot", return_value=snapshot) as staff_read:
                    units = live_units.units_in(owner.name, listing)
                    self.assertEqual(units[0].status, expected)
                    self.assertEqual(units[0].machine, machine)
                    output = unit_phases.table(units, {}, repository=self.root, snapshot=snapshot,
                                               census_read=LOCAL)
                    if machine == "mac":
                        self.assertIn("**first** (mac) — idle", output)
                        self.assertIn("**second** (—) — idle", output)
                    else:
                        self.assertNotIn("(natedev)", output)
                        self.assertIn("**first** — idle", output)
                staff_read.assert_called_once_with()

    def test_read_failures_print_below_the_table_and_send_one_configured_message(self) -> None:
        self.assert_anomaly_delivery(send_code=0)

    def test_failed_anomaly_send_keeps_the_table_and_exit_code_and_adds_one_line(self) -> None:
        self.assert_anomaly_delivery(send_code=1)

    def test_skipped_anomaly_send_keeps_the_table_and_exit_code_without_an_extra_line(self) -> None:
        self.assert_anomaly_delivery(send_code=0, send_output="SKIPPED: repeat window")

    def test_anomaly_keys_follow_the_joined_text_and_use_the_configured_window(self) -> None:
        config = self.root / "table-conf/production.conf"
        _ = write_config_fixture(config, "units_anomaly_repeat_minutes=2.5\n")
        holder = fixture_member("producer", name="anomaly-recipient")
        _ = staff.move_duty(staff.Duty.UNIT_ANOMALIES, holder.id)
        messages = (("anomaly: census took longer than 10 s", "anomaly: café unreadable"),
                    ("anomaly: census took longer than 10 s", "anomaly: café unreadable"),
                    ("anomaly: census took longer than 11 s", "anomaly: café unreadable"))
        sender = Mock(return_value=subprocess.CompletedProcess(["send.py"], 0, "SKIPPED: repeat window", ""))
        output = io.StringIO()
        with (patch.object(unit_phases, "subprocess", SimpleNamespace(run=sender)), contextlib.redirect_stdout(output)):
            for message in messages:
                unit_phases.send_anomalies(message)
        self.assertEqual(sender.call_count, 3)
        keys: list[str] = []
        for call, message in zip(sender.call_args_list, messages, strict=True):
            command = cast(list[str], call.args[0])
            keys.append(command[command.index("--key") + 1])
            self.assertEqual(command[command.index("--text") + 1], "\n".join(message))
            self.assertEqual(command[command.index("--repeat-minutes") + 1], "2.5")
        self.assertEqual(keys, ["unit-anomalies:b488aba285f2", "unit-anomalies:b488aba285f2",
                               "unit-anomalies:7d046a634ca9"])
        self.assertEqual(output.getvalue(), "")

    def test_unknown_unit_status_precedes_the_census(self) -> None:
        marked = live_units.LiveUnit("example", None, status="unknown", owner=unit_lookup.UnknownUnit("pane list denied"))
        self.assertEqual(unit_phases.director_status(marked), "unknown")

    def test_unreadable_anomaly_repeat_key_reports_one_line_without_a_send(self) -> None:
        sender = Mock()
        output = io.StringIO()
        with (patch.object(conf.ConfigRead, "number", side_effect=conf.Unusable("repeat setting unavailable")) as number,
              patch.object(unit_phases, "subprocess", SimpleNamespace(run=sender)), contextlib.redirect_stdout(output)):
            unit_phases.send_anomalies(("anomaly: census unavailable",))
        number.assert_called_once_with("units_anomaly_repeat_minutes")
        sender.assert_not_called()
        self.assertEqual(output.getvalue(), "anomaly: could not send unit anomalies: repeat setting unavailable\n")

    def assert_anomaly_delivery(self, *, send_code: int, send_output: str = "") -> None:
        _ = self.git("init", "-q", "-b", "main")
        from scripts.production import session_staff

        doc = self.root / "production.md"
        _ = doc.write_text("# Production\n- **Merge branch:** main\n")
        owner = fixture_member("showrunner", name="anomaly-owner", doc=staff.LiveDoc("natedev", doc))
        _ = staff.move_duty(staff.Duty.UNIT_ANOMALIES, owner.id)
        member = fixture_member("unit", name="member", parent=owner.id)
        config = self.root / "config"
        config.mkdir()
        _ = write_config_fixture(config / "production.conf",
                                 "unit_anomalies_to=unit-anomalies\nunits_anomaly_repeat_minutes=60\n")
        _ = write_config_fixture(config / "user_zone.conf")
        def observed(*, record: staff.StaffSnapshot, running: object = None) -> tuple[session_staff.LabeledSession, ...]:
            self.assertEqual(record.by_id(member.id), member)
            self.assertIsNone(running)
            for pid, identity in enumerate(("unread-codex", "unread-claude"), 920000):
                session_staff.report_anomaly(f"pid {pid}: {identity}: session record is unreadable", pid=pid)
            return ()

        output, errors = io.StringIO(), io.StringIO()
        sender = Mock(return_value=subprocess.CompletedProcess(
            ["send.py"], send_code, "fixture delivery detail" if send_code else send_output,
            "fixture send failed\nfixture failure detail" if send_code else ""))
        with (patch.dict(os.environ, {"CONF_DIR": str(config)}),
              patch.object(unit_lookup, "observed_session_labels", side_effect=observed),
              patch.object(unit_lookup, "member_sources", return_value=session_staff.MemberSources(())),
              patch.object(unit_phases, "production_records", return_value={}),
              patch.object(unit_phases, "subprocess", SimpleNamespace(run=sender)),
              contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors)):
            result = unit_phases.main(["--production", owner.name])
        self.assertEqual(result, 0, errors.getvalue())
        lines = output.getvalue().splitlines()
        table_end = max(index for index, line in enumerate(lines) if line.startswith("| "))
        self.assertEqual(lines[:table_end + 1], [
            "working 0 · waiting to merge 0 · waiting on other work 0 · idle 1 · 1 units", "",
            "| Unit | Director |", "| --- | --- |", "| member | exited |", "",
            "**member** — idle", "",
            "| Item | Work | State |", "| --- | --- | --- |",
            "| Now | Nothing to do | No plan or queued work |",
        ])
        anomalies = [line for line in lines if line.startswith("anomaly:")
                     and ("unread-codex" in line or "unread-claude" in line)]
        self.assertEqual(len(anomalies), 2, output.getvalue())
        for identity in ("unread-codex", "unread-claude"):
            matching = [line for line in anomalies if identity in line]
            self.assertEqual(len(matching), 1, output.getvalue())
            self.assertGreater(lines.index(matching[0]), table_end)
        self.assertNotIn("anomaly:", errors.getvalue())
        sender.assert_called_once()
        call = sender.call_args
        assert call is not None
        command = cast(list[str], call.args[0])
        self.assertEqual(command[command.index("--to") + 1], f"staff:{owner.id}")
        self.assertRegex(command[command.index("--key") + 1], r"^unit-anomalies:[0-9a-f]{12}$")
        self.assertEqual(command[command.index("--repeat-minutes") + 1], "60")
        message = command[command.index("--text") + 1]
        for line in anomalies:
            self.assertIn(line, message)
        extra = [line for line in lines[table_end + 1:] if line.strip() and line not in anomalies]
        self.assertEqual(len(extra), 1 if send_code else 0, output.getvalue())
        if send_code:
            self.assertEqual(extra, [
                f"anomaly: could not send unit anomalies to staff:{owner.id}: "
                + "stderr: fixture send failed fixture failure detail stdout: fixture delivery detail"
            ])
        self.assertEqual(staff.by_id(member.id), member)

    def test_table_without_anomalies_sends_no_message(self) -> None:
        _ = self.git("init", "-q", "-b", "main")
        doc = self.root / "production.md"
        _ = doc.write_text("# Production\n- **Merge branch:** main\n")
        owner = fixture_member("showrunner", name="quiet-owner", doc=staff.LiveDoc("natedev", doc))
        member = fixture_member("unit", name="member", parent=owner.id)
        from scripts.production import session_staff

        output = io.StringIO()
        sender = Mock()
        with (patch.object(unit_lookup, "observed_session_labels", return_value=()),
              patch.object(unit_lookup, "member_sources", return_value=session_staff.MemberSources(())),
              patch.object(unit_phases, "production_records", return_value={}),
              patch.object(unit_phases, "subprocess", SimpleNamespace(run=sender)), contextlib.redirect_stdout(output)):
            result = unit_phases.main(["--production", owner.name])
        self.assertEqual(result, 0)
        self.assertIn("**member** — idle", output.getvalue())
        self.assertNotIn("anomaly:", output.getvalue())
        sender.assert_not_called()
        self.assertEqual(staff.by_id(member.id), member)

    def test_census_failure_preserves_director_presence_and_reports_workers_unknown(self) -> None:
        _ = self.git("init", "-q", "-b", "main")
        doc = self.root / "production.md"
        _ = doc.write_text("# Production\n- **Merge branch:** main\n")
        owner = fixture_member("showrunner", name="failed-owner", doc=staff.LiveDoc("natedev", doc))
        _ = staff.move_duty(staff.Duty.UNIT_ANOMALIES, owner.id)
        _ = fixture_member("unit", name="member", parent=owner.id)
        from scripts.production import session_staff

        output = io.StringIO()
        sender = Mock(return_value=subprocess.CompletedProcess(["send.py"], 0, "", ""))
        with (patch.object(unit_lookup, "observed_session_labels", return_value=()),
              patch.object(unit_lookup, "member_sources", return_value=session_staff.MemberSources(())),
              patch.object(unit_phases, "production_records", return_value={}),
              patch.object(census, "read", return_value=census.CensusFailed("census took longer than 10 s")),
              patch.object(unit_phases, "subprocess", SimpleNamespace(run=sender)), contextlib.redirect_stdout(output)):
            result = unit_phases.main(["--production", owner.name])
        self.assertEqual(result, 0)
        lines = output.getvalue().splitlines()
        table_end = max(index for index, line in enumerate(lines) if line.startswith("| "))
        self.assertEqual(lines[:table_end + 1], [
            "working 0 · waiting to merge 0 · waiting on other work 0 · idle 0 · unknown 1 · 1 units", "",
            "| Unit | Director |", "| --- | --- |", "| member | exited |", "",
            "**member** — unknown", "",
            "| Item | Work | State |", "| --- | --- | --- |",
            "| Now | Not recorded | Workers unavailable; who runs cannot be determined |",
            "| Next | Not recorded | The director has not chosen the next task |"])
        self.assertEqual([line for line in lines if line.startswith("anomaly:")],
                         ["anomaly: census took longer than 10 s"])
        sender.assert_called_once()
        arguments = cast(list[str], sender.call_args.args[0])
        self.assertEqual(arguments[arguments.index("--to") + 1], f"staff:{owner.id}")

    def production_document(self, doc: Path) -> None:
        _ = self.git("init", "-q", "-b", "main")
        _ = doc.write_text(doc.read_text() + "\n- **Merge branch:** main\n")
        _ = fixture_member("showrunner", name="show", doc=staff.LiveDoc(remote.local_machine(), doc))

    def test_main_keeps_plan_history_functions_intact_while_it_reads_and_renders(self) -> None:
        doc = self.root / "production.md"
        _ = doc.write_text("# Production\n", encoding="utf-8")
        self.production_document(doc)
        headers = plan_history.run_started_event
        paths = plan_history.resolve_plan_path
        scans = plan_history.plan_runs
        calls: list[str] = []

        def records(_doc: Path) -> dict[str, object]:
            self.assertIs(plan_history.run_started_event, headers)
            self.assertIs(plan_history.resolve_plan_path, paths)
            self.assertIs(plan_history.plan_runs, scans)
            calls.append("records")
            return {}

        def render(_units: list[live_units.LiveUnit], _records: dict[str, object], *, zone: ZoneInfo,
                   census_read: census.Census | census.CensusFailed, columns: int | None, repository: Path) -> str:
            self.assertIs(plan_history.run_started_event, headers)
            self.assertIs(plan_history.resolve_plan_path, paths)
            self.assertIs(plan_history.plan_runs, scans)
            self.assertIsInstance(zone, ZoneInfo)
            self.assertIs(census_read, LOCAL)
            self.assertIsNone(columns)
            self.assertEqual(repository, self.root)
            calls.append("table")
            return "phase table"

        output = io.StringIO()
        with (patch.object(live_units, "read_units", return_value=live_units.UnitListing([unit("one", live("one"))], ())),
              patch.object(unit_phases, "production_records", side_effect=records),
              patch.object(unit_phases, "table", side_effect=render),
              contextlib.redirect_stdout(output)):
            self.assertEqual(unit_phases.main(["--production", "show"]), 0)
        self.assertEqual(calls, ["records", "table"])
        self.assertEqual(output.getvalue(), "phase table\n")
        self.assertIs(plan_history.run_started_event, headers)
        self.assertIs(plan_history.resolve_plan_path, paths)
        self.assertIs(plan_history.plan_runs, scans)

    def test_main_reads_shared_history_once_for_multiple_unit_plans(self) -> None:
        from scripts.production import session_staff

        doc = self.root / "production.md"
        _ = doc.write_text("# Production\n")
        self.production_document(doc)
        history = self.root / "history" / "runs"
        history.mkdir(parents=True)
        run_files: list[Path] = []
        for name in ("one", "two"):
            tree = self.root / name
            member = recorded_unit("show", name, tree, doc, plan="plan.md")
            _ = (tree / "plan.md").write_text(
                "# Plan\n### Phase 1 — First work · status: todo\n### Phase 2 — Later work · status: todo\n")
            folder = self.root / "runs" / name
            folder.mkdir(parents=True)
            _ = (folder / unit_runs.STATE_FILE).write_text(json.dumps({
                "owner_staff_id": member.id, "open_phases": [{"id": "1", "instance_id": name, "status": "active"}],
            }))
            _ = staff.set_run(member.id, staff.OpenRun(folder))
            path = history / f"{name}.jsonl"
            events: list[dict[str, object]] = [
                {"event_type": "run_started", "owner_staff_id": member.id, "run_id": name,
                 "working_dir": str(tree), "plan_doc": "plan.md", "run_started_at": 100},
                {"event_type": "phase_started", "phase_id": "1", "phase_title": "First work",
                 "phase_instance_id": name, "phase_started_at": 110},
                {"event_type": "pass_started", "phase_id": "1", "phase_instance_id": name,
                 "pass_instance_id": name, "pass_kind": "impl", "pass_activity": f"write {name}"},
            ]
            _ = path.write_text("".join(json.dumps(event) + "\n" for event in events))
            run_files.append(path)
        output = io.StringIO()
        with (patch.object(unit_lookup, "member_sources", return_value=session_staff.MemberSources(())),
              patch.object(unit_lookup, "observed_session_labels", return_value=()),
              patch.object(plan_history, "run_started_event", wraps=plan_history.run_started_event) as headers,
              patch.object(staff, "snapshot", wraps=staff.snapshot) as staff_reads,
              patch.object(census, "read", wraps=census.read) as census_reads,
              patch.object(io, "open", wraps=io.open) as opened,
              patch.object(pass_recorder, "now_epoch", return_value=230),
              contextlib.redirect_stdout(output)):
            self.assertEqual(unit_phases.main(["--production", "show"]), 0)
        self.assertCountEqual([call.args[0] for call in headers.call_args_list], run_files)
        self.assertEqual(staff_reads.call_count, 1)
        self.assertEqual(census_reads.call_count, 1)
        for path in run_files:
            with self.subTest(run=path.name):
                reads = sum(call.args[0] == path for call in opened.call_args_list)
                self.assertEqual(reads - 1, 1, "Read the run events once after the header read.")
        self.assertEqual(output.getvalue().splitlines(), [
            "working 0 · waiting to merge 0 · waiting on other work 0 · idle 0 · unknown 2 · 2 units", "",
            "| Unit | Director | Progress | Phase | ETA Next |", "| --- | --- | --- | --- | --- |",
            "| one | exited | 🟨⬜ | 1 · 2m elapsed | no ETA stated |", "| two | exited | 🟨⬜ | 1 · 2m elapsed | no ETA stated |", "",
            "Progress: 🟩 done · 🟨 open · ⬜ not started", "",
            "**one** — unknown", "",
            "| Item | Work | State |", "| --- | --- | --- |",
            "| Now | First work (1) | Director's current step not recorded |",
            "| Next | Later work (2) | Not started |", "",
            "**two** — unknown", "",
            "| Item | Work | State |", "| --- | --- | --- |",
            "| Now | First work (1) | Director's current step not recorded |",
            "| Next | Later work (2) | Not started |",
        ])

    def test_without_a_production_the_callers_staff_name_selects_it(self) -> None:
        owner = fixture_member("showrunner", name="table-owner")
        _ = fixture_member("unit", name="a", parent=owner.id)
        doc = self.root / "show-production.md"
        _ = doc.write_text("# Production\n", encoding="utf-8")
        self.production_document(doc)
        out = io.StringIO()
        with (patch.dict("os.environ", {"CLAUDE_CODE_SESSION_ID": "caller"}),
              patch.object(showrunners, "own_name", return_value="show") as found,
              patch.object(live_units, "read_units", return_value=live_units.UnitListing([unit("a", live("a"))], ())),
              patch.object(unit_phases, "production_records", return_value={}),
              contextlib.redirect_stdout(out)):
            self.assertEqual(unit_phases.main([]), 0)
        found.assert_called_once_with()
        self.assertIn("**a** — idle", out.getvalue())

    def test_a_session_that_is_no_showrunner_is_told_to_name_the_production(self) -> None:
        err = io.StringIO()
        with (patch.object(showrunners, "own_name", return_value=""),
              contextlib.redirect_stderr(err)):
            self.assertEqual(unit_phases.main([]), 1)
        self.assertIn("pass --production", err.getvalue())

    def test_style_kind_routes_to_the_ticket_table(self) -> None:
        doc = self.root / "style-production.md"
        _ = doc.write_text(f"# Production\n- **Kind:** style\n- **Merge branch:** style/main\n"
                           + "- **Branch point:** main\n")
        write_style_units(doc)
        self.production_document(doc)
        _ = subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True,
                           timeout=10)
        owner = fixture_member("showrunner", name="show", doc=staff.LiveDoc(remote.local_machine(), doc))
        _ = fixture_member("unit", name="names", parent=owner.id,
                           worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        units = [unit("names", live("names"))]
        records: dict[str, object] = {"names": {"plan": "/tmp/claude/names.md"}}
        output = io.StringIO()
        with (patch.object(live_units, "read_units", return_value=live_units.UnitListing(units, ())),
              patch.object(phase_table, "show_production", return_value=json.dumps(records)),
              patch.object(style_units, "table", return_value="ticket table") as tickets,
              patch.object(style_ledger, "ledger_location", return_value=style_ledger.LedgerLocation(
                  self.root, self.root / "ledger.sqlite")) as locate,
              patch.object(unit_phases, "table") as phases,
              contextlib.redirect_stdout(output)):
            self.assertEqual(unit_phases.main(["--production", "show"]), 0)
        tickets.assert_called_once_with(units, records, doc=doc, ledger_paths={"names": self.root / "ledger.sqlite"})
        locate.assert_called_once_with(self.root)
        phases.assert_not_called()
        self.assertEqual(output.getvalue(), "ticket table\n")

        unordered = [unit("zulu", live("zulu")), units[0], unit("Alpha", live("Alpha"))]
        output = io.StringIO()
        with (patch.object(live_units, "read_units", return_value=live_units.UnitListing(unordered, ())),
              patch.object(phase_table, "show_production", return_value=json.dumps(records)),
              patch.object(style_units, "table", return_value="sorted ticket table") as tickets,
              patch.object(style_ledger, "ledger_location", return_value=style_ledger.LedgerLocation(
                  self.root, self.root / "ledger.sqlite")),
              contextlib.redirect_stdout(output)):
            self.assertEqual(unit_phases.main(["--production", "show"]), 0)
        tickets.assert_called_once_with([unordered[2], units[0], unordered[0]], records, doc=doc,
                                        ledger_paths={"names": self.root / "ledger.sqlite"})
        self.assertEqual(output.getvalue(), "sorted ticket table\n")

    def test_product_parent_reports_direct_style_units_and_product_units(self) -> None:
        from scripts.style import style_config

        doc = self.root / "product-production.md"
        _ = doc.write_text("# Production\n- **Kind:** product\n- **Merge branch:** main\n")
        write_style_units(doc, (style_config.StyleUnitAssignment(
            "cargo-liner-style", ("names", "values", "types", "modules")),))
        self.production_document(doc)
        style_unit = unit("cargo-liner-style", live("cargo-liner-style"))
        product_unit = unit("feature", live("feature"))
        units = [product_unit, style_unit]
        output = io.StringIO()
        before = doc.read_bytes()
        with (patch.object(live_units, "read_units", return_value=live_units.UnitListing(units, ())),
              patch.object(phase_table, "show_production", return_value="{}"),
              patch.object(unit_phases, "style_ledger_paths", return_value={}),
              patch.object(unit_phases, "table", return_value="product table") as phases,
              patch.object(style_units, "table", return_value="ticket table") as tickets,
              contextlib.redirect_stdout(output)):
            self.assertEqual(unit_phases.main(["--production", "show"]), 0)
        phases.assert_called_once_with([product_unit], {}, zone=read_production("show").zone,
                                                 census_read=LOCAL, columns=None, repository=self.root)
        tickets.assert_called_once_with([style_unit], {}, doc=doc, ledger_paths={})
        self.assertEqual(doc.read_bytes(), before)
        self.assertEqual(output.getvalue(), "product table\n\nticket table\n")

    def test_other_or_absent_kind_keeps_the_phase_table(self) -> None:
        owner = fixture_member("showrunner", name="table-owner")
        _ = fixture_member("unit", name="a", parent=owner.id)
        for kind in ("", "- **Kind:** feature\n"):
            with self.subTest(kind=kind):
                doc = self.root / "phase-production.md"
                _ = doc.write_text("# Production\n" + kind, encoding="utf-8")
                self.production_document(doc)
                units = [unit("a", live("a"))]
                output = io.StringIO()
                with (patch.object(live_units, "read_units", return_value=live_units.UnitListing(units, ())),
                      patch.object(unit_phases, "production_records", return_value={}),
                      patch.object(style_units, "table") as tickets, contextlib.redirect_stdout(output)):
                    self.assertEqual(unit_phases.main(["--production", "show"]), 0)
                tickets.assert_not_called()
                self.assertEqual(output.getvalue(),
                    "working 0 · waiting to merge 0 · waiting on other work 0 · idle 1 · 1 units\n\n"
                    + "| Unit | Director |\n| --- | --- |\n| a | unknown |\n\n"
                    + "**a** — idle\n\n| Item | Work | State |\n| --- | --- | --- |\n"
                    + "| Now | Nothing to do | No plan or queued work |\n")

                unordered = [unit("zulu", live("zulu"))._replace(machine="natedev"),
                             unit("Beta", live("Beta"))._replace(machine="mac"),
                             unit("alpha", live("alpha"))._replace(machine="natedev")]
                output = io.StringIO()
                with (patch.object(live_units, "read_units", return_value=live_units.UnitListing(unordered, ())),
                      patch.object(unit_phases, "production_records", return_value={}),
                      patch.object(style_units, "table") as tickets, contextlib.redirect_stdout(output)):
                    self.assertEqual(unit_phases.main(["--production", "show"]), 0)
                tickets.assert_not_called()
                self.assertEqual([line.split(" — ")[0] for line in output.getvalue().splitlines()
                                  if line.startswith("**")],
                                 ["**alpha** (natedev)", "**Beta** (mac)", "**zulu** (natedev)"])
                self.assertEqual(output.getvalue().count("| Now |"), 3)
                self.assertEqual(output.getvalue().count("| Next |"), 3)

    def test_a_missing_plan_folder_keeps_ledger_data_and_an_unresolved_worktree_keeps_its_row(self) -> None:
        _ = subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
        _ = self.enterContext(patch.dict(os.environ, {"STYLE_LEDGER_STATE_DIR": str(self.root / "state")}))  # pyright: ignore[reportAny]
        doc = self.root / "style-production.md"
        _ = doc.write_text(f"# Production\n- **Kind:** style\n- **Merge branch:** style/main\n"
                           + "- **Branch point:** main\n")
        write_style_units(doc)
        self.production_document(doc)
        owner = fixture_member("showrunner", name="show", doc=staff.LiveDoc(remote.local_machine(), doc))
        for name, folder in (("names", self.root), ("types", self.root / "gone")):
            _ = fixture_member("unit", name=name, parent=owner.id,
                               worktree=staff.PresentWorktree(remote.local_machine(), folder))
        decision = self.root / "decision.md"
        names = next(row for row in staff.initial_snapshot().find(kind="unit", parent=owner.id) if row.name == "names")
        _ = decision.write_text(f"---\nstatus: open\nunit: {names.id}\nplan: approved\nstyle_rule_blob: names\n---\n")
        database = style_ledger.ledger_location(self.root).database
        database.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(database)) as connection, connection:
            _ = connection.executescript("""
                CREATE TABLE rule_texts(blob TEXT, text BLOB);
                CREATE TABLE tickets(id TEXT,unit TEXT,kind TEXT,family TEXT,rule TEXT,crate TEXT,
                    files TEXT,sites TEXT,rules TEXT,finding_ids TEXT,state TEXT,created_at TEXT);
                CREATE TABLE held_findings(proposal TEXT,state TEXT,build_ticket TEXT,built_at TEXT);
                CREATE TABLE refill_results(unit TEXT,at TEXT,outcome TEXT,split_at TEXT,
                    ready INTEGER,changed INTEGER,structure INTEGER,other INTEGER);
            """)
            _ = connection.execute("INSERT INTO rule_texts VALUES ('names',?)", (b"---\nfamily: names\n---\n",))
            _ = connection.execute("INSERT INTO tickets VALUES ('12',?,'proposal','names',"
                + "'global:rust/read.md','alpha','[]','[]','[]','[\"one\"]','assigned','2026-10-01')", (str(names.id),))
            _ = connection.execute("INSERT INTO held_findings VALUES (?,'filed','12','')", (str(decision),))
        output = io.StringIO()
        with (patch.object(live_units, "read_units", return_value=live_units.UnitListing([unit("names", live("names")),
                                                                        unit("types", live("types"))], ())),
              patch.object(phase_table, "show_production", return_value=json.dumps({
                  "names": {"unavailable": "plan cannot be read"},
                  "types": {"unavailable": "worktree cannot be read"}})),
              contextlib.redirect_stdout(output)):
            self.assertEqual(unit_phases.main(["--production", "show"]), 0)
        self.assertIn("| names | idle | #12 · read · alpha · 1 finding | starting 1 finding | 0 | 0 | 1 |", output.getvalue())
        self.assertIn("| types | idle | idle | idle | 0 | 0 | 0 |", output.getvalue())

    def test_production_of_reads_the_staff_row_addressed_to_the_session(self) -> None:
        doc = self.root / "show-production.md"
        for name, target in (("showrunner-other", "session:someone-else"), ("showrunner-show", "session:caller")):
            directory = self.root / name
            directory.mkdir()
            _ = (directory / "conf").write_text(
                f"TARGET={target}\nCHECK=zsh /opt/production_check.sh show\n", encoding="utf-8")
        caller = fixture_runtime_id("unit-phases-caller")
        _ = fixture_member("showrunner", name="show", runtime_id=caller, doc=staff.LiveDoc(remote.local_machine(), doc))
        self.assertEqual(showrunners.production_of(caller, self.root), doc)
        self.assertIsNone(showrunners.production_of("nobody", self.root))
        self.assertIsNone(showrunners.production_of("", self.root))



from scripts.production.staff_test_support import StaffTestCase


class BranchLedgerLocationTests(StaffTestCase):
    def test_style_ledger_uses_the_staff_worktree(self) -> None:
        fixture = self.separated_unit_folders()
        paths = unit_phases.style_ledger_paths(fixture.doc, [live_units.LiveUnit("member", None)])
        self.assertEqual(paths, {"member": style_ledger.ledger_location(fixture.worktree).database})


if __name__ == "__main__":
    _ = unittest.main()

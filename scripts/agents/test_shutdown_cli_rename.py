"""Test shutdown cli rename."""
from __future__ import annotations
import fcntl
import io
import json
import math
import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
from contextvars import Context
from dataclasses import replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import cast, final, override
from unittest import mock
from scripts.herdr import herdr_types
from scripts.agents import code_mode
from scripts.direct import progress_history
from scripts.herdr import pane_reader, herdr, worker_panes
from scripts.herdr.test_worker_panes import PaneWorld
from scripts.lib import atomic_file, build_folders, build_copies, git_files, models_registry, unit_runs
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.git_test_support import fixture_git_environment as shared_fixture_git_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import write_registry
from scripts.lib.unit_runs_test_support import bind_private_run_roots
from scripts.message import roster, session_records, sessions, session_send
from scripts.production import (
    unit_move, staff, unit_config, worker, change_review, production_admission, production_lifecycle,
    update_registration,
)
from scripts.production.admission_test_support import finished_move_receipt, write_legacy_receipt
from scripts.production.change_review_test_support import pictured_changes
from scripts.production.production_doc import Refusal, read_production
from scripts.production.production_names import MERGE_CHECKOUT_FIELD
from scripts.production.staff_test_support import (
    use_direct_git_locks, fixture_list_producer,
    stop_at_staff_write, fixture_member, fixture_unit_saved_name, fixture_worker, StaffTestCase,
    fixture_runtime_id, CHECKOUT,
)
from scripts.agents import shutdown, remote, stop_resume, restart, producer_lifecycle
from scripts.worktree import worktree_records, worktrees
from scripts.production import rename_test_support as support
from scripts.production.rename_test_support import (
    FAIL_GIT_MOVE_INDEX, NEW, OLD, ProductionRenameFixture, RenameDisplays,
)
from scripts.production.rename_rerun_test_support import file_versions, final_files, saved_fixture
from scripts.production.cli_fixture import invoke_cli
from scripts.production.rename_unit_test_support import (
    FolderRenameFixture, FolderSessionFixture, UnitRenameFixture,
)
from scripts.usage import agents_log
from scripts.agents.shutdown_cli_test_support import session, setUpModule as setup_shutdown, write_shutdown_fixture_setting


def setUpModule() -> None:
    setup_shutdown()
    use_direct_git_locks()


@final
class WorkerRenameTests(StaffTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(mock.patch.object(shutdown, "rename_send_notice"))

    def test_duplicate_owner_name_keeps_staff_and_stopped_worker_panes_unchanged(self) -> None:

        world = PaneWorld()
        world.setup(self)
        runner = fixture_member("showrunner", name="TEST-runner")
        owner = fixture_member("unit", name="TEST-old", parent=runner.id)
        _ = fixture_member("unit", name="TEST-taken", parent=runner.id)
        child = fixture_worker("review", owner.id)
        world.add(owner, "w1:p0")
        world.add(child, "w1:p1", live=False, label="TEST-old-review")
        world.record(child, "w1:p1")
        before = self.staff_file.read_bytes()

        def retitle(pane: str, title: str, *, tab: bool = True) -> bool:
            del tab
            world.locations[pane]["label"] = title
            return True

        with mock.patch.object(world, "retitle", side_effect=retitle):
            arguments = ["rename", str(owner.id), "TEST-taken"]
            refused = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments, dict(os.environ), CHECKOUT)
            self.assertNotEqual(refused.returncode, 0, refused.stderr)
            self.assertEqual(self.staff_file.read_bytes(), before)
            self.assertEqual(world.locations["w1:p1"]["label"], "TEST-old-review")
            arguments = ["rename", str(owner.id), "TEST-free"]
            result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments, dict(os.environ), CHECKOUT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(world.locations["w1:p1"]["label"], "TEST-free-review")
        self.assertIsInstance(worker_panes.observe(owner.id, staff.snapshot())[0], worker_panes.StoppedWorker)

    def test_owner_rename_keeps_workers_findable_closable_and_dispatchable(self) -> None:
        from contextlib import chdir
        from scripts.herdr.test_worker_panes import WorkerPaneTests

        for kind in ("unit", "showrunner"):
            with self.subTest(kind=kind):
                fixture = WorkerPaneTests()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                write_text_atomic(fixture.root / "conf/production.conf",
                                  "# range: 0.01..\nrename_command_timeout_seconds=30\n")
                owner = (staff.rename(fixture.parent.id, "TEST-old") if kind == "unit" else
                         fixture_member("showrunner", name="TEST-old", parent=fixture.parent.parent))
                fixture.parent_id = owner.id
                if kind == "showrunner":
                    fixture.world.add(owner, "w2:p0", workspace="w2", tab="w2:t2")
                _ = fixture.enterContext(chdir(fixture.root))
                _ = subprocess.run(["git", "init", "-q", "-b", "TEST-checkout", str(fixture.root)],
                                   check=True, capture_output=True, text=True)
                started = fixture.start("impl", "impl")
                self.assertIsInstance(started, worker_panes.OpenWorker)
                assert isinstance(started, worker_panes.OpenWorker)
                stopped = fixture.worker("review")
                location = fixture.world.locations[started.pane]
                fixture.world.add(stopped, "w1:p9", live=False, label="TEST-old-review",
                                  workspace=str(location["workspace_id"]), tab=str(location["tab_id"]))
                fixture.world.record(stopped, "w1:p9")
                old_name = fixture.world.agent_names[-1]
                agents = {old_name: started.pane}
                original_run = fixture.world.run

                def run(*arguments: str, deadline: float = math.inf) -> str:
                    if arguments[:2] == ("agent", "rename"):
                        pane, name = arguments[2:]
                        previous = next(key for key, value in agents.items() if value == pane)
                        del agents[previous]
                        agents[name] = pane
                        fixture.world.commands.append(arguments)
                        return ""
                    return original_run(*arguments, deadline=deadline)

                failed_panes = {"w1:p9"}

                def retitle(pane: str, title: str, *, tab: bool = True) -> bool:
                    del tab
                    if pane in failed_panes:
                        failed_panes.remove(pane)
                        raise herdr_types.HerdrFailure("fixture retitle failed")
                    changed = fixture.world.locations[pane]["label"] != title
                    fixture.world.locations[pane]["label"] = title
                    return changed

                arguments = ["rename", str(owner.id), "TEST-new"]
                with (mock.patch.object(fixture.world, "run", side_effect=run),
                      mock.patch.object(fixture.world, "retitle", side_effect=retitle),
                      mock.patch.object(fixture.world, "save_layout")):
                    failed = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                        dict(os.environ), CHECKOUT)
                    self.assertIn("fixture retitle failed", failed.stderr)
                    self.assertEqual(staff.by_id(owner.id), owner)
                    result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                        dict(os.environ), CHECKOUT)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(agents, {"TEST-new-impl": started.pane})
                self.assertEqual(fixture.world.locations[started.pane]["label"], "TEST-new-impl")
                self.assertNotIn(old_name, [pane["label"] for pane in fixture.world.locations.values()])
                self.assertNotIn("impl", [pane["label"] for pane in fixture.world.locations.values()])
                self.assertEqual(fixture.world.locations["w1:p9"]["label"], "TEST-new-review")
                self.assertIsInstance(fixture.observation(stopped), worker_panes.StoppedWorker)
                self.assertIsInstance(fixture.observation(started.row), worker_panes.OpenWorker)
                fixture.completed_dispatch(started.row, "impl")
                closed = worker_panes.close(owner.id, staff.WorkerName.parse("impl"))
                self.assertIsInstance(closed, worker_panes.Closed)
                self.assertNotIn(started.pane, fixture.world.locations)
                resumed = fixture.start("impl", "impl")
                self.assertIsInstance(resumed, worker_panes.OpenWorker)
                assert isinstance(resumed, worker_panes.OpenWorker)
                self.assertEqual(resumed.row.id, started.row.id)
                self.assertEqual(fixture.world.agent_names[-1], "TEST-new-impl")
                self.assertEqual(fixture.world.locations[resumed.pane]["label"], "TEST-new-impl")
                self.assertNotIn(old_name, [pane["label"] for pane in fixture.world.locations.values()])

        class QualifiedWorkerCase(Enum):
            OWNER_SUFFIX = "a prefix ends with the owner name"
            OWNER_PREFIX = "the owner name is the prefix"
            UNDECIDED = "the prefix does not end with the owner name"
            DASHED_ROLE = "the bare role contains a dash"
            NUMBERED_DASHED_ROLE = "the bare role contains a dash and digits"
            UNDECIDED_DASHED_ROLE = "an undecided prefix keeps the dashed role"
            SHELL_NO_TWIN = "the renamed row retains its shell pane"
            PROCESS_UNKNOWN = "the shell process evidence is temporarily unreadable"
            TERMINAL_UNKNOWN = "the shell terminal evidence is temporarily incomplete"
            RETIRE_REFUSED = "a live native process prevents retirement"
            CLOSED_CLASH = "the old row has no pane or active dispatch"
            MISLEADING_LABEL = "another native owner has the old worker display name"
            ACTIVE_CLASH = "the old row has an active dispatch"
            OPEN_CLASH = "the old row has an open pane"
            SHELL_CLASH = "the old row retains its shell pane"

        for owner_kind in ("unit", "showrunner"):
            for scenario in QualifiedWorkerCase:
                with self.subTest(owner_kind=owner_kind, migration=scenario):
                    fixture = WorkerPaneTests()
                    fixture.setUp()
                    try:
                        _ = fixture.enterContext(mock.patch.object(unit_runs, "ASTRA_RUN_ROOT", fixture.root / "astra"))
                        owner = (staff.rename(fixture.parent.id, "TEST-handler") if owner_kind == "unit" else
                                 fixture_member("showrunner", name="TEST-handler", parent=fixture.parent.parent))
                        fixture.parent_id = owner.id
                        if owner_kind == "showrunner":
                            fixture.world.add(owner, "w2:p0", workspace="w2", tab="w2:t2")
                        bare = ("astra-designer" if scenario in (QualifiedWorkerCase.DASHED_ROLE,
                                QualifiedWorkerCase.UNDECIDED_DASHED_ROLE) else
                                "astra-reviewer1481574" if scenario is QualifiedWorkerCase.NUMBERED_DASHED_ROLE else "review")
                        prefix = ("TEST-handler" if scenario is QualifiedWorkerCase.OWNER_PREFIX else
                                  "TEST-handler-enhancements" if scenario in (QualifiedWorkerCase.UNDECIDED,
                                      QualifiedWorkerCase.UNDECIDED_DASHED_ROLE) else
                                  "cargo-liner-TEST-handler")
                        qualified = fixture.worker(prefix + "-" + bare)
                        twins = (QualifiedWorkerCase.CLOSED_CLASH, QualifiedWorkerCase.MISLEADING_LABEL, QualifiedWorkerCase.ACTIVE_CLASH,
                                 QualifiedWorkerCase.OPEN_CLASH, QualifiedWorkerCase.SHELL_CLASH,
                                 QualifiedWorkerCase.RETIRE_REFUSED)
                        bare_twins = [fixture.worker("review")] if scenario in twins else []
                        later = ([fixture.worker(prefix + "-impl")] if scenario is QualifiedWorkerCase.RETIRE_REFUSED else [])
                        if scenario is QualifiedWorkerCase.RETIRE_REFUSED:
                            live = session(qualified.current_session, qualified.name, os.getpid())
                            live["procStart"] = sessions.process_start(os.getpid()) or ""
                            write_text_atomic(sessions.sessions_dir() / f"{os.getpid()}.json", json.dumps(live))
                        dispatches: list[str] = []
                        if scenario is QualifiedWorkerCase.ACTIVE_CLASH:
                            dispatch_run = fixture.run_state()
                            prompt = fixture.root / "TEST-prompt.txt"
                            write_text_atomic(prompt, "Review the TEST change.")
                            dispatches.append(progress_history.begin_dispatch(dispatch_run, slot=qualified.name, phase="earlier", role="review",
                                worker_name=qualified.name, worker_id=qualified.id, launcher_command=["assign.sh"],
                                prompt=prompt, kind="review", lens=""))
                        recovery_cases = (QualifiedWorkerCase.PROCESS_UNKNOWN, QualifiedWorkerCase.TERMINAL_UNKNOWN)
                        shell_cases = (QualifiedWorkerCase.SHELL_NO_TWIN, *recovery_cases)
                        if scenario in (QualifiedWorkerCase.OPEN_CLASH, QualifiedWorkerCase.SHELL_CLASH, *shell_cases):
                            fixture.world.add(qualified, "w1:p9", live=scenario is QualifiedWorkerCase.OPEN_CLASH,
                                              workspace="w2" if owner_kind == "showrunner" and scenario in shell_cases else "w1",
                                              tab="w2:t2" if owner_kind == "showrunner" and scenario in shell_cases else "w1:t1")
                        if scenario is QualifiedWorkerCase.PROCESS_UNKNOWN:
                            fixture.world.unknown["w1:p9"] = "TEST process evidence unavailable"
                        if scenario is QualifiedWorkerCase.TERMINAL_UNKNOWN:
                            fixture.world.locations["w1:p9"]["terminal_id"] = ""
                        if scenario is QualifiedWorkerCase.MISLEADING_LABEL:
                            foreign = fixture_member("showrunner", name="foreign-native-owner")
                            fixture.world.add(foreign, "w1:foreign", label=qualified.name)
                        before = fixture.staff_file.read_bytes()
                        arguments = ["rename", str(owner.id), owner.name]
                        interruptions = (["before label", "after label"]
                                         if scenario is QualifiedWorkerCase.SHELL_NO_TWIN else [])
                        def retitle(pane: str, title: str, *, tab: bool = True) -> bool:
                            del tab
                            if pane == "w1:p9" and interruptions == ["before label", "after label"]:
                                del interruptions[0]
                                raise herdr_types.HerdrFailure("TEST interrupted before label")
                            changed = fixture.world.locations[pane]["label"] != title
                            fixture.world.locations[pane]["label"] = title
                            if pane == "w1:p9" and interruptions:
                                del interruptions[0]
                                raise herdr_types.HerdrFailure("TEST interrupted after label")
                            return changed
                        server_read, server_command = fixture.world.result, fixture.world.run
                        workspace_labels = {"w1": "unit", "w2": "other"}
                        def migration_read(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
                            result = server_read(*arguments, deadline=deadline)
                            if arguments[:2] == ("workspace", "list"):
                                for space in cast(list[dict[str, object]], result["workspaces"]):
                                    space["label"] = workspace_labels[str(space["workspace_id"])]
                            return result
                        def migration_command(*arguments: str, deadline: float = math.inf) -> str:
                            if arguments[:2] == ("workspace", "rename"):
                                workspace_labels[arguments[2]] = arguments[3]
                            return server_command(*arguments, deadline=deadline)
                        with (mock.patch.object(fixture.world, "retitle", side_effect=retitle),
                              mock.patch.object(fixture.world, "result", side_effect=migration_read),
                              mock.patch.object(fixture.world, "run", side_effect=migration_command),
                              mock.patch.object(fixture.world, "save_layout"),
                              mock.patch.object(worker, "end", wraps=worker.end) as end):
                            if scenario is QualifiedWorkerCase.SHELL_NO_TWIN:
                                for point in ("before label", "after label"):
                                    interrupted = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                                             dict(os.environ), CHECKOUT)
                                    self.assertNotEqual(interrupted.returncode, 0, interrupted.stderr)
                                    self.assertIn("TEST interrupted " + point, interrupted.stderr)
                                    self.assertEqual(fixture.staff_file.read_bytes(), before)
                            result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                                dict(os.environ), CHECKOUT)
                            self.assertEqual(result.returncode, 0, result.stderr)
                            if scenario in recovery_cases:
                                self.assertEqual(fixture.staff_file.read_bytes(), before)
                                self.assertEqual(fixture.world.locations["w1:p9"]["label"], qualified.name)
                                reason = ("TEST process evidence unavailable" if scenario is QualifiedWorkerCase.PROCESS_UNKNOWN
                                          else "recovery terminal identity is missing or duplicated")
                                self.assertEqual([line for line in result.stderr.splitlines()
                                                  if line.startswith(qualified.name + " (")], [
                                    f"{qualified.name} ({qualified.id}): kept; {reason}"])
                                fixture.world.unknown.clear()
                                fixture.world.locations["w1:p9"]["terminal_id"] = "terminal-w1:p9"
                                result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                                    dict(os.environ), CHECKOUT)
                                self.assertEqual(result.returncode, 0, result.stderr)
                            unqualified = scenario in (QualifiedWorkerCase.UNDECIDED, QualifiedWorkerCase.UNDECIDED_DASHED_ROLE)
                            unchanged_count = len(bare_twins) + int(unqualified)
                            worker_names = "worker name" if unchanged_count == 1 else "worker names"
                            summary = (f"{unchanged_count} {worker_names} unchanged: no qualified prefix for {owner.name}\n"
                                       if unchanged_count else "")
                            self.assertTrue(result.stderr.endswith(summary), result.stderr)
                            migration_errors = result.stderr.removesuffix(summary) if summary else result.stderr
                            if scenario in (QualifiedWorkerCase.UNDECIDED, QualifiedWorkerCase.UNDECIDED_DASHED_ROLE):
                                self.assertEqual(fixture.staff_file.read_bytes(), before)
                                self.assertEqual(result.stderr, summary)
                            elif scenario is QualifiedWorkerCase.RETIRE_REFUSED:
                                self.assertEqual(staff.by_id(qualified.id), qualified)
                                self.assertEqual(staff.by_id(bare_twins[0].id), bare_twins[0])
                                self.assertEqual(staff.by_id(later[0].id), replace(later[0], name="impl"))
                                self.assertEqual(migration_errors.splitlines(), [
                                    f"{qualified.name} ({qualified.id}) and {bare_twins[0].name} ({bare_twins[0].id}): kept; "
                                    + f"{qualified.id}: native session is live (pid {os.getpid()}); stop it before removing its row"])
                                end.assert_called_once()
                            elif scenario in (QualifiedWorkerCase.CLOSED_CLASH, QualifiedWorkerCase.MISLEADING_LABEL):
                                self.assertEqual(staff.snapshot().find(kind="worker", parent=owner.id), bare_twins)
                                end.assert_called_once()
                                self.assertEqual(migration_errors, "")
                            elif scenario in (QualifiedWorkerCase.ACTIVE_CLASH, QualifiedWorkerCase.OPEN_CLASH,
                                              QualifiedWorkerCase.SHELL_CLASH):
                                self.assertEqual(fixture.staff_file.read_bytes(), before)
                                reason = (f"active dispatch {dispatches[0]}" if scenario is QualifiedWorkerCase.ACTIVE_CLASH else
                                          "the old pane is not closed")
                                twin = bare_twins[0]
                                self.assertEqual(migration_errors.splitlines(), [
                                    f"{qualified.name} ({qualified.id}) and {twin.name} ({twin.id}): kept; {reason}"])
                                end.assert_not_called()
                            else:
                                self.assertEqual(staff.by_id(qualified.id), replace(qualified, name=bare))
                                self.assertEqual(migration_errors, "")
                                if scenario in shell_cases:
                                    current = staff.by_id(qualified.id)
                                    assert current is not None
                                    self.assertEqual(fixture.world.locations["w1:p9"]["label"], owner.name + "-" + bare)
                                    observed = worker_panes.observe_worker(owner.id, current, staff.snapshot())
                                    self.assertIsInstance(observed, worker_panes.StoppedWorker)
                                    assert isinstance(observed, worker_panes.StoppedWorker)
                                    self.assertEqual(observed.pane, "w1:p9")
                            retained = fixture.staff_file.read_bytes()
                            panes = {pane: dict(value) for pane, value in fixture.world.locations.items()}
                            again = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                               dict(os.environ), CHECKOUT)
                            self.assertEqual(again.returncode, 0, again.stderr)
                            self.assertEqual(fixture.staff_file.read_bytes(), retained)
                            self.assertEqual(fixture.world.locations, panes)
                            remaining = staff.snapshot().find(kind="worker", parent=owner.id)
                            current = staff.by_id(qualified.id)
                            still_qualified = current is not None and current.name == qualified.name and not unqualified
                            unchanged_count = len(remaining) - int(still_qualified)
                            worker_names = "worker name" if unchanged_count == 1 else "worker names"
                            repeated_summary = (f"{unchanged_count} {worker_names} unchanged: no qualified prefix for {owner.name}\n"
                                                if unchanged_count else "")
                            self.assertEqual(again.stderr, migration_errors + repeated_summary)
                            self.assertEqual(again.stdout, "unchanged\n")
                            self.assertEqual(fixture.world.stops, [])
                            self.assertEqual(fixture.world.closed, [])
                    finally:
                        fixture.doCleanups()

    def test_owner_self_rename_summarizes_bare_and_foreign_worker_names(self) -> None:
        from scripts.herdr.test_worker_panes import WorkerPaneTests

        for kind in ("unit", "showrunner"):
            with self.subTest(kind=kind):
                fixture = WorkerPaneTests()
                fixture.setUp()
                try:
                    owner = (staff.rename(fixture.parent.id, "TEST-style") if kind == "unit" else
                             fixture_member("showrunner", name="TEST-style", parent=fixture.parent.parent))
                    fixture.parent_id = owner.id
                    names = ("review", "review2", "style-ticket-1493", "held-check-3", "foreign-impl")
                    rows = [fixture.worker(name) for name in names]
                    qualified = fixture.worker("project-TEST-style-test")
                    output, errors = io.StringIO(), io.StringIO()
                    with redirect_stdout(output), redirect_stderr(errors):
                        changed = shutdown.rename_qualified_workers(owner)
                    self.assertTrue(changed)
                    self.assertEqual(errors.getvalue(), "5 worker names unchanged: no qualified prefix for TEST-style\n")
                    self.assertEqual(output.getvalue(), "")
                    self.assertEqual([staff.by_id(row.id) for row in rows], rows)
                    self.assertEqual(staff.by_id(qualified.id), replace(qualified, name="test"))
                    before = fixture.staff_file.read_bytes()
                    output, errors = io.StringIO(), io.StringIO()
                    with redirect_stdout(output), redirect_stderr(errors):
                        changed = shutdown.rename_qualified_workers(owner)
                    self.assertFalse(changed)
                    self.assertEqual(errors.getvalue(), "6 worker names unchanged: no qualified prefix for TEST-style\n")
                    self.assertEqual(output.getvalue(), "")
                    self.assertEqual(fixture.staff_file.read_bytes(), before)
                finally:
                    fixture.doCleanups()

    def test_owner_self_rename_does_not_use_process_scoped_former_names(self) -> None:
        from scripts.herdr.test_worker_panes import WorkerPaneTests

        fixture = WorkerPaneTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        owner = staff.rename(fixture.parent.id, "TEST-widget")
        old_worker = fixture.worker("widget-enhancements-impl")
        live = session(str(owner.current_session), owner.name, os.getpid())
        live["formerNames"] = ["widget-enhancements"]
        live["procStart"] = sessions.process_start(os.getpid()) or ""
        path = sessions.sessions_dir() / f"{os.getpid()}.json"
        write_text_atomic(path, json.dumps(live))
        arguments = ["rename", str(owner.id), owner.name]
        for registered in (True, False):
            with self.subTest(registered=registered):
                if not registered:
                    path.unlink()
                before = fixture.staff_file.read_bytes()
                result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                    dict(os.environ), CHECKOUT)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "1 worker name unchanged: no qualified prefix for TEST-widget\n")
                self.assertEqual(staff.by_id(old_worker.id), old_worker)
                self.assertEqual(fixture.staff_file.read_bytes(), before)

    def test_worker_id_rename_keeps_the_full_pane_label_and_shared_tab(self) -> None:

        owner = fixture_member("showrunner", name="TEST-owner")
        unit = fixture_member("unit", name="TEST-member", parent=owner.id)
        for kind in ("claude", "codex"):
            with self.subTest(kind=kind):
                backend = (staff.ClaudeBackend() if kind == "claude"
                           else staff.CodexBackend(self.root / "codex"))
                row = fixture_worker(f"TEST-{kind}-worker", unit.id, backend=backend)
                name = f"TEST-{kind}-renamed"
                displays = RenameDisplays(row, backend=kind)
                arguments = ["rename", str(row.id), name]
                with displays.installed():
                    result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                        dict(os.environ), CHECKOUT)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(staff.by_id(row.id), replace(row, name=name))
                title = f"{unit.name}-{name}"
                self.assertEqual(displays.commands, [("pane", "rename", "probe-pane", title)])
                self.assertEqual((displays.pane, displays.tab, displays.workspace), (title, "previous", "previous"))

    def test_unavailable_worker_pane_keeps_the_staff_rename_and_reports_one_anomaly(self) -> None:

        owner = fixture_member("showrunner", name="TEST-owner")
        unit = fixture_member("unit", name="TEST-member", parent=owner.id)
        row = fixture_worker("TEST-worker", unit.id)
        arguments = ["rename", str(row.id), "TEST-renamed"]
        with mock.patch.object(herdr.Herdr, "retitle_row", side_effect=herdr_types.HerdrFailure("pane unavailable")):
            result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments, dict(os.environ), CHECKOUT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(staff.by_id(row.id), replace(row, name="TEST-renamed"))
        self.assertEqual(result.stderr.splitlines(), ["anomaly: worker display: pane unavailable"])


@final
class NamedProfileRenameTests(StaffTestCase):
    prefix = "i1716-rename-2-"
    registry: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        PaneWorld().setup(self)
        self.registry = self.root / "conf" / "models.conf"
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(self.registry),
                                                                      "MODELS_CONFIG_TIER_ONLY": "1"})))
        _ = self.enterContext(mock.patch.object(shutdown, "rename_send_notice"))
        _ = self.enterContext(mock.patch.object(producer_lifecycle, "old_name_files", return_value=()))
        _ = self.enterContext(mock.patch("scripts.production.broadcast.broadcast", return_value=[]))

    def invoke_rename(self, old: str, new: str) -> subprocess.CompletedProcess[str]:
        arguments = ["rename", old, new]
        return invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments, dict(os.environ), CHECKOUT)

    def resolve_profiles(self, *members: staff.StaffRow) -> object:
        command = """
import json, sys
from scripts.lib import models_registry
from scripts.production import staff
from scripts.production.development_roles import base_kind

record = staff.snapshot()
configuration = models_registry.preview_snapshot()
profiles = []
for kind, identity in zip(sys.argv[1::2], sys.argv[2::2], strict=True):
    member = record.by_id(staff.StaffId(identity))
    assert member is not None and member.kind == kind
    owner = models_registry.resolve_profile_owner(base_kind(member.kind), identity, record)
    profile = models_registry.resolve_owned_profile(owner, configuration)
    profiles.append([profile.key.removesuffix(".model"), profile.triple.value(), profile.settings.service_tier])
print(json.dumps(profiles))
"""
        result = subprocess.run([sys.executable, "-c", command,
                                 *(value for member in members for value in (member.kind, member.id))],
                                cwd=CHECKOUT, capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stderr)
        return cast(object, json.loads(result.stdout))

    def test_showrunner_rename_keeps_encoded_profiles_and_namesakes(self) -> None:
        old, new, literal = (self.prefix + suffix for suffix in ("ops#1=on", "ops=2#on", "ops%231%3Don"))
        owner = fixture_member("showrunner", name=old)
        other = fixture_member("showrunner", name=literal)
        control = fixture_member("showrunner", name="control-old")
        unit_name, inherited_name = self.prefix + "duplicate", self.prefix + "inherited"
        child = fixture_member("unit", name=unit_name, parent=owner.id)
        inherited = fixture_member("unit", name=inherited_name, parent=owner.id)
        namesake = fixture_member("unit", name=unit_name, parent=other.id)
        old_key, new_key, literal_key = (self.prefix + suffix for suffix in
                                         ("ops%231%3Don", "ops%3D2%23on", "ops%25231%253Don"))
        source, destination = f"showrunner.{old_key}", f"showrunner.{new_key}"
        child_source, child_destination = f"unit.{old_key}/{unit_name}", f"unit.{new_key}/{unit_name}"
        neighbor = f"unit.{literal_key}/{unit_name}"
        _ = write_registry(self.registry, {"roles": {
            source: "claude:opus:high", f"showrunner.{literal_key}": "claude:haiku:low",
            child_source: "codex:gpt-test:xhigh", neighbor: "claude:sonnet:medium",
            "unit": "claude:sonnet:low", "showrunner.control-old": "claude:sonnet:high",
        }, "service_tiers": {child_source: "fast"}})

        for previous, target in ((old, new), (control.name, "control-new")):
            result = self.invoke_rename(previous, target)
            self.assertEqual(result.returncode, 0, result.stderr)

        saved = self.registry.read_text(encoding="utf-8").splitlines()
        self.assertFalse(any(line.startswith((source + "=", child_source + "=")) for line in saved))
        self.assertNotIn("showrunner.control-old=claude:sonnet:high", saved)
        self.assertIn("showrunner.control-new=claude:sonnet:high", saved)
        self.assertEqual(staff.by_id(control.id), replace(control, former_names=(*control.former_names, control.name), name="control-new"))
        self.assertEqual(self.resolve_profiles(owner, child, inherited, other, namesake), [
            [destination, "claude:opus:high", ""], [child_destination, "codex:gpt-test:xhigh", "fast"],
            ["unit", "claude:sonnet:low", ""], [f"showrunner.{literal_key}", "claude:haiku:low", ""],
            [neighbor, "claude:sonnet:medium", ""],
        ])

    def test_unit_and_worker_rename_keep_their_profiles(self) -> None:
        owner = fixture_member("showrunner", name=self.prefix + "owner")
        unit = fixture_member("unit", name=self.prefix + "unit", parent=owner.id)
        namesake_owner = fixture_member("showrunner", name=self.prefix + "namesake-owner")
        namesake = fixture_member("unit", name=self.prefix + "shared-name", parent=namesake_owner.id)
        unique = fixture_member("unit", name=self.prefix + "unique-name", parent=owner.id)
        worker = fixture_worker(self.prefix + "worker", unit.id)
        worker = staff.set_worker_role(worker.id, staff.KnownWorkerRole("review"))
        control_parent = fixture_member("showrunner", name="control-parent")
        control = fixture_member("unit", name="control-old", parent=control_parent.id)
        unit_key, worker_key = f"unit.{unit.name}", f"worker.{worker.id}"
        unique_key, namesake_key = f"unit.{unique.name}", f"unit.{namesake_owner.name}/{namesake.name}"
        new_unit = self.prefix + "renamed-unit-member"
        _ = write_registry(self.registry, {"roles": {
            unit_key: "claude:opus:high", worker_key: "codex:gpt-test:medium", "unit.control-old": "claude:haiku:low",
            unique_key: "claude:opus:low", namesake_key: "claude:sonnet:medium",
        }})
        for row, target in ((unit, new_unit), (unique, namesake.name), (worker, self.prefix + "renamed-worker"),
                            (control, "control-new")):
            result = self.invoke_rename(row.id, target)
            self.assertEqual(result.returncode, 0, result.stderr)
        saved = self.registry.read_text(encoding="utf-8").splitlines()
        self.assertFalse(any(line.startswith(unit_key + "=") for line in saved))
        self.assertFalse(any(line.startswith((unique_key + "=", f"unit.{namesake.name}=")) for line in saved))
        self.assertNotIn("unit.control-old=claude:haiku:low", saved)
        self.assertIn("unit.control-new=claude:haiku:low", saved)
        self.assertEqual(staff.by_id(control.id), replace(control, name="control-new", former_names=(control.name,)))
        self.assertEqual(self.resolve_profiles(unit, worker, unique, namesake), [
            [f"unit.{new_unit}", "claude:opus:high", ""], [worker_key, "codex:gpt-test:medium", ""],
            [f"unit.{owner.name}/{namesake.name}", "claude:opus:low", ""], [namesake_key, "claude:sonnet:medium", ""],
        ])

    def test_live_rename_to_a_test_name_moves_the_profile(self) -> None:
        runner = fixture_member("showrunner", name=self.prefix + "gate-owner")
        live_parent = fixture_member("showrunner", name="control-parent")
        live = fixture_member("unit", name="control-live", parent=live_parent.id)
        test = fixture_member("test_unit", name="gate-test-source", parent=runner.id)
        live_target, test_target = self.prefix + "from-live", "renamed-test-member"
        _ = write_registry(self.registry, {"roles": {
            f"unit.{live.name}": "claude:haiku:high", f"unit.{test.name}": "claude:opus:high",
        }})
        for member, target, queries in ((live, live_target, 0), (test, test_target, 1)):
            with (self.subTest(source=member.name),
                  mock.patch.object(staff, "pending_profile_rename", wraps=staff.pending_profile_rename) as pending):
                result = self.invoke_rename(member.id, target)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(pending.call_count, queries)
        self.assertEqual(staff.by_id(live.id), replace(live, name=live_target, former_names=(live.name,)))
        self.assertNotIn(f"unit.{live.name}=", self.registry.read_text(encoding="utf-8"))
        self.assertEqual(self.resolve_profiles(live, test), [
            [f"unit.{live_target}", "claude:haiku:high", ""],
            [f"unit.{test_target}", "claude:opus:high", ""],
        ])

    def test_test_unit_rename_preserves_the_live_namesakes_bare_profile(self) -> None:
        live_parent = fixture_member("showrunner", name="live-rename-parent")
        test_parent = fixture_member("test_showrunner", name="test-rename-parent")
        live = fixture_member("unit", name="alpha", parent=live_parent.id)
        test = fixture_unit_saved_name(fixture_member("test_unit", name="test-alpha", parent=test_parent.id), live.name)
        bare_key = f"unit.{live.name}"
        test_key = f"unit.{test_parent.name}/{test.name}"
        _ = write_registry(self.registry, {"roles": {bare_key: "claude:haiku:high", test_key: "claude:opus:high"}})
        target = self.prefix + "renamed-alpha"
        target_key = f"unit.{test_parent.name}/{target}"

        result = self.invoke_rename(test.id, target)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(f"{test_key}=", self.registry.read_text())
        self.assertEqual(staff.by_id(live.id), live)
        self.assertEqual(staff.by_id(test.id), replace(test, name=target, former_names=(test.name,)))
        self.assertEqual(self.resolve_profiles(live, test), [
            [bare_key, "claude:haiku:high", ""], [target_key, "claude:opus:high", ""],
        ])

    def test_pending_live_renames_do_not_hold_unowned_test_unit_addresses(self) -> None:
        for changed in ("unit", "showrunner"):
            with self.subTest(changed=changed):
                live_parent = fixture_member("showrunner", name=f"live-{changed}")
                test_parent = fixture_member("test_showrunner", name=f"test-{changed}")
                name = f"alpha-for-{changed}-rename"
                old_name = "old" if changed == "unit" else name
                live = fixture_member("unit", name=old_name, parent=live_parent.id)
                test = fixture_unit_saved_name(
                    fixture_member("test_unit", name=f"test-alpha-{changed}", parent=test_parent.id), name)
                member, target = (live, name) if changed == "unit" else (live_parent, "renamed-live")
                parent_name = live_parent.name if changed == "unit" else target
                selector = f"{parent_name}/{name}"
                _ = self.registry.write_text("[roles]\nunit=claude:opus:high\n" +
                                             f"unit.{live_parent.name}/{old_name}=claude:sonnet:high\n")

                with (mock.patch.object(models_registry, "publish_profile_ownership",
                                        side_effect=OSError("interrupt profile publication")),
                      self.assertRaisesRegex(OSError, "interrupt profile publication")):
                    _ = staff.rename(member.id, target)

                self.assertIn(live.id, staff.pending_profile_owner((f"unit.{selector}.model",), staff.StaffId("")))
                record = staff.snapshot()
                with self.assertRaisesRegex(ValueError, "^no unit owns "):
                    _ = models_registry.resolve_profile_owner("unit", selector, record)
                owner = models_registry.resolve_profile_owner("unit", test.id, record)
                self.assertIsInstance(owner, models_registry.EnrolledProfileOwner)

    def test_rename_collision_keeps_the_original_profiles(self) -> None:
        old, new = self.prefix + "collision-source", self.prefix + "collision-target"
        owner = fixture_member("showrunner", name=old)
        control = fixture_member("showrunner", name="control-old")
        first_name, second_name = self.prefix + "first", self.prefix + "second"
        first = fixture_member("unit", name=first_name, parent=owner.id)
        second = fixture_member("unit", name=second_name, parent=owner.id)
        first_key, second_key = f"unit.{old}/{first_name}", f"unit.{old}/{second_name}"
        _ = write_registry(self.registry, {"roles": {
            f"showrunner.{old}": "claude:opus:high", first_key: "claude:sonnet:high",
            second_key: "claude:opus:low", f"unit.{new}/{second_name}": "claude:opus:low",
            "showrunner.control-old": "claude:sonnet:high", "showrunner.control-new": "claude:haiku:low",
        }})
        before = self.registry.read_bytes()
        result = self.invoke_rename(old, new)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(f"unit.{new}/{second_name}", result.stderr)
        self.assertEqual(staff.by_id(owner.id), owner)
        self.assertEqual(self.resolve_profiles(owner, first, second), [
            [f"showrunner.{old}", "claude:opus:high", ""], [first_key, "claude:sonnet:high", ""],
            [second_key, "claude:opus:low", ""],
        ])
        result = self.invoke_rename(control.name, "control-new")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("showrunner.control-new", result.stderr)
        self.assertEqual(staff.by_id(control.id), control)
        self.assertEqual(self.registry.read_bytes(), before)

    def test_showrunner_rename_recovers_the_profile_and_log_after_a_staff_write_failure(self) -> None:
        _ = write_shutdown_fixture_setting(self.registry.parent / "machines.conf")
        checkout = self.root / "checkout"
        checkout.mkdir()
        _ = subprocess.run(["git", "init", "-q"], cwd=checkout, check=True, timeout=TEST_HANG_GUARD_SECS)
        document, log = checkout / "plan.md", checkout / "existing.log"
        write_text_atomic(document, "# Test plan\n")
        write_text_atomic(log, "Keep the log entry.\n")
        old, new = "test-log-source", "test-log-target"
        owner = fixture_member("test_showrunner", name=old, doc=staff.LiveDoc("natedev", document),
                               showrunner_log=staff.ShowrunnerLog(Path(log.name)))
        owner = staff.publish_owner(owner, owner.current_session, "claude", "natedev",
                                    started_at=datetime.now(timezone.utc))
        control = fixture_member("showrunner", name="control-old")
        _ = write_registry(self.registry, {"roles": {
            f"showrunner.{old}": "claude:opus:high", "showrunner.control-old": "claude:haiku:low",
        }})
        review_lists, review_links = self.root / "review-lists", self.root / "review-links"
        review_lists.mkdir()
        review_links.mkdir()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "CHANGE_REVIEW_DIR": str(review_lists), "REVIEW_LINKS_ROOT": str(review_links),
            "SCRATCH_HOLDS": str(self.root / "holds.json"), "NEXT_STATE_DIR": str(self.root / "next"),
        })))
        review_lists_before = {}
        for name in (old, control.name):
            path = change_review.list_file(name)
            content = change_review.skeleton(path, document, change_review.today())
            write_text_atomic(path, content)
            review_lists_before[path] = content
        real_write = atomic_file.write_text_atomic
        publish = models_registry.publish_profile_ownership

        def publish_without_rename_locks(*arguments: object, **options: object) -> str:
            for folder in (checkout, review_lists):
                descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(descriptor)
            with (review_links / ".review-link-delivery.lock").open("a") as delivery:
                fcntl.flock(delivery, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return cast(Callable[..., str], publish)(*arguments, **options)

        def fail_staff_write(path: Path, contents: str, **options: object) -> None:
            if path == self.staff_file:
                raise OSError("interrupted the staff publication")
            cast(Callable[..., None], real_write)(path, contents, **options)

        with (mock.patch.object(atomic_file, "write_text_atomic", side_effect=fail_staff_write),
              mock.patch.object(models_registry, "publish_profile_ownership", side_effect=publish_without_rename_locks)
              as publication):
            result = self.invoke_rename(old, new)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("interrupted the staff publication", result.stderr)
        publication.assert_called_once()
        self.assertEqual(staff.by_id(owner.id), owner)
        self.assertIn(f"showrunner.{new}=claude:opus:high", self.registry.read_text(encoding="utf-8"))
        self.assertEqual({path: path.read_text() for path in review_lists.glob("*.md")}, review_lists_before)
        session = staff.native_id(fixture_runtime_id(self.prefix + "resumed-showrunner"))
        home = self.root / "claude-home"
        opening = stop_resume.code_mode_opening(owner, staff.snapshot(), checkout, home,
                                                code_mode.CodeModeSwitch(home / "old.jsonl"))
        _ = opening.before_prompt(herdr.SessionTranscript(home, session))
        resumed = staff.by_id(owner.id)
        assert resumed is not None and isinstance(owner.ownership, staff.RecordedOwnership)
        self.assertEqual(resumed.current_session, session)
        self.assertEqual(resumed.ownership, staff.RecordedOwnership(owner.ownership.generation + 1, "claude", "natedev"))
        with mock.patch.object(change_review, "rename_list", side_effect=OSError("interrupted the review rename")):
            interrupted = self.invoke_rename(old, new)
        self.assertNotEqual(interrupted.returncode, 0, interrupted.stdout)
        self.assertIn("interrupted the review rename", interrupted.stderr)
        self.assertIsNone(staff.pending_profile_rename(owner.id, new))
        self.assertEqual(change_review.list_file(old).read_text(), review_lists_before[change_review.list_file(old)])
        result = self.invoke_rename(owner.id, new)
        self.assertEqual(result.returncode, 0, result.stderr)
        renamed = staff.by_id(owner.id)
        assert renamed is not None
        self.assertEqual((renamed.name, renamed.current_session, renamed.ownership, renamed.home),
                         (new, session, resumed.ownership, staff.SessionHome(home)))
        for previous, target in ((old, new), (control.name, "control-new")):
            result = self.invoke_rename(previous, target)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(change_review.list_file(previous).exists())
            self.assertIn(f"showrunner: {target}\n", change_review.list_file(target).read_text())
        self.assertFalse(log.exists())
        self.assertEqual((checkout / f"{new}-log.log").read_text(encoding="utf-8"), "Keep the log entry.\n")
        self.assertEqual(staff.by_id(control.id), replace(control, former_names=(*control.former_names, control.name), name="control-new"))
        self.assertIn("showrunner.control-new=claude:haiku:low", self.registry.read_text(encoding="utf-8"))
        self.assertEqual(self.resolve_profiles(owner), [[f"showrunner.{new}", "claude:opus:high", ""]])

    def test_producer_rename_recovers_after_the_staff_write(self) -> None:
        _ = fixture_list_producer()
        _ = write_shutdown_fixture_setting(self.registry.parent / "machines.conf")
        _ = self.enterContext(mock.patch.object(roster, "peer_roster", return_value=roster.Roster([], [])))
        _ = self.enterContext(mock.patch.object(herdr, "live_sessions", return_value=[]))
        members = [fixture_member("test_producer", name="test-producer-" + selector)
                   for selector in ("id", "name")]
        control = fixture_member("producer", name="control-producer")
        profile = "claude:opus:high"
        _ = write_registry(self.registry, {"roles": {f"producer.{row.name}": profile for row in (*members, control)}})
        record_stage = staff.record_profile_stage

        def interrupt_completion(identity: str, stage: staff.ProfilePublished | staff.ProfileComplete
                                 | staff.ProfileRejected) -> None:
            if isinstance(stage, staff.ProfileComplete):
                raise OSError("interrupted profile completion")
            record_stage(identity, stage)

        for member, retry in zip(members, (members[0].id, members[1].name), strict=True):
            with self.subTest(retry=retry):
                target = self.prefix + member.name + "-new"
                with mock.patch.object(staff, "record_profile_stage", side_effect=interrupt_completion):
                    failed = self.invoke_rename(member.id, target)
                self.assertNotEqual(failed.returncode, 0, failed.stdout)
                self.assertIn("interrupted profile completion", failed.stderr)
                self.assertEqual(staff.by_id(member.id), replace(member, former_names=(*member.former_names, member.name), name=target))
                self.assertEqual(staff.pending_profile_rename(member.id, target), member)
                self.assertTrue(producer_lifecycle.pending_rename(member.id))

                result = self.invoke_rename(retry, target)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIsNone(staff.pending_profile_rename(member.id, target))
                self.assertFalse(producer_lifecycle.pending_rename(member.id))
                self.assertNotIn(f"producer.{member.name}={profile}", self.registry.read_text().splitlines())
                self.assertEqual(self.resolve_profiles(member), [[f"producer.{target}", profile, ""]])

        control_target = self.prefix + "from-control-producer"
        with mock.patch.object(staff, "recover_profile_rename", wraps=staff.recover_profile_rename) as recover:
            with mock.patch.object(shutdown, "rename_repair_displays", side_effect=OSError("interrupted display repair")):
                failed = self.invoke_rename(control.id, control_target)
            self.assertNotEqual(failed.returncode, 0, failed.stdout)
            self.assertIn("interrupted display repair", failed.stderr)
            result = self.invoke_rename(control.id, control_target)
        recover.assert_not_called()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(staff.by_id(control.id), replace(control, former_names=(*control.former_names, control.name), name=control_target))
        self.assertIn(f"producer.{control_target}={profile}", self.registry.read_text().splitlines())

    def test_refused_producer_rename_keeps_the_original_profile(self) -> None:
        producer = fixture_member("producer", name=self.prefix + "producer")
        taken = fixture_member("showrunner", name=self.prefix + "taken")
        control = fixture_member("producer", name="morty")
        _ = self.enterContext(mock.patch.object(staff, "list_keeper_id", return_value=control.id))
        key = f"producer.{producer.name}"
        _ = write_registry(self.registry, {"roles": {key: "claude:opus:high", "producer.morty": "claude:opus:low"}})
        before = self.registry.read_bytes()
        for row, target, reason in ((producer, taken.name, "another staff row"),
                                    (control, "control-new", "keep the List producer")):
            with self.subTest(owner=row.name):
                result = self.invoke_rename(row.name, target)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(reason, result.stderr)
                self.assertEqual(staff.by_id(row.id), row)
                self.assertEqual(self.registry.read_bytes(), before)


@final
class ProductionRenameTests(support.ProductionRenameFixture):
    renamed_log = staff.ShowrunnerLog(Path(f"{NEW}-log.log"))
    @override
    def setUp(self) -> None:
        super().setUp()
        git_environment = shared_fixture_git_environment(self.root.parent)
        self.env.update({key: value for key, value in git_environment.items() if key.startswith("GIT_")})
        with mock.patch.dict(os.environ, self.env, clear=True):
            write_legacy_receipt(self.production_row().id)

    def test_same_name_repairs_a_log_named_for_another_showrunner(self) -> None:
        row = self.production_row()
        assert isinstance(row.showrunner_log, staff.ShowrunnerLog)
        folder_path = row.showrunner_log.path
        for filename, expected in (("natedev-log.md", f"{row.name}-log.md"), ("handoff.md", "handoff.md")):
            with self.subTest(filename=filename):
                stale = staff.ShowrunnerLog(folder_path.with_name(filename))
                row = staff.rename(row.id, row.name, showrunner_log=stale)
                log = read_production(row).log
                write_text_atomic(log, "Keep this log entry.\n")
                result = self.run_command(row.name, row.name)
                self.assert_success(result)
                repaired = staff.ShowrunnerLog(folder_path.with_name(expected))
                self.assertEqual(staff.by_id(row.id), replace(row, showrunner_log=repaired))
                self.assertEqual(read_production(row.id).log.read_text(), "Keep this log entry.\n")
                self.assertEqual(log.exists(), filename == expected)
                row = staff.by_id(row.id) or row

    def test_same_name_keeps_a_pane_with_another_native_session(self) -> None:
        row = self.production_row()
        displays = support.RenameDisplays(row)
        other = pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(fixture_runtime_id("another-live-session")), "probe-generation", {})
        with (displays.installed(), mock.patch.object(pane_reader, "native_process", return_value=other)):
            result = self.run_command(row.name, row.name)
        self.assert_success(result)
        self.assertEqual(displays.commands, [])
        self.assertEqual((displays.pane, displays.tab, displays.workspace), ("previous",) * 3)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn("anomaly:", result.stderr)
        self.assertEqual(staff.by_id(row.id), row)

    def test_same_name_reports_an_unavailable_display_and_succeeds(self) -> None:
        row = self.production_row()
        displays = support.RenameDisplays(row)
        with (displays.installed(), mock.patch.object(pane_reader.HerdrReader, "panes",
                side_effect=herdr_types.HerdrFailure("display unavailable"))):
            result = self.run_command(row.name, row.name)
        self.assert_success(result)
        self.assertEqual(result.stderr.strip(), "anomaly: set_displays: display unavailable")
        self.assertEqual(staff.by_id(row.id), row)

    def test_same_name_repairs_displays_without_an_update_timer(self) -> None:
        row = self.production_row()
        (self.notifier / f"showrunner-{row.name}" / "conf").unlink()
        displays = support.RenameDisplays(row)
        with displays.installed():
            result = self.run_command(row.name, row.name)
        self.assert_success(result)
        self.assertEqual((displays.pane, displays.tab, displays.workspace), (row.name,) * 3)
        self.assertEqual(staff.by_id(row.id), row)

    def test_same_name_repairs_the_current_session_and_keeps_an_old_session(self) -> None:
        row = self.production_row()
        current = staff.native_id(fixture_runtime_id("showrunner-session-after-clear"))
        row = staff.update_current_session(row.current_session, current)
        record = sessions.SessionRecord(sessionId=current, name="previous", pid=998041,
            procStart="probe-generation", updatedAt=1, formerNames=[], tmux="", entrypoint="cli", messagingSocketPath="")
        path = self.root / "state/sessions/998041.json"
        old_path = self.root / "state/sessions/998042.json"
        self.write(path, json.dumps(record))
        self.write(old_path, json.dumps({**record, "sessionId": row.id, "pid": 998042}))
        before = old_path.read_bytes(), old_path.stat().st_mtime_ns
        displays = support.RenameDisplays(row)
        displays.pane = displays.tab = displays.workspace = row.name
        with (displays.installed(), mock.patch.object(sessions, "running_session", return_value=True),
              mock.patch.object(session_records, "running_session", return_value=True)):
            self.assert_success(self.run_command(row.name, row.name))
            self.assertEqual(json.loads(path.read_text())["name"], row.name)
            settled = path.read_bytes(), path.stat().st_mtime_ns
            rerun = self.run_command(row.name, row.name)
        self.assert_success(rerun)
        self.assertEqual(rerun.stdout.strip(), "unchanged")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), settled)
        self.assertEqual((old_path.read_bytes(), old_path.stat().st_mtime_ns), before)
        self.assertEqual(staff.by_id(row.id), row)

    def test_same_name_repairs_each_display_and_keeps_the_current_row(self) -> None:
        row = self.production_row()
        row = staff.update_current_session(row.current_session, staff.native_id(fixture_runtime_id("showrunner-after-clear")))
        for field in ("pane", "tab", "workspace"):
            with self.subTest(field=field):
                displays = support.RenameDisplays(row)
                displays.pane = displays.tab = displays.workspace = row.name
                setattr(displays, field, "previous")
                before = self.snapshot()
                with displays.installed():
                    result = self.run_command(row.name, row.name)
                    self.assert_success(result)
                    self.assertNotIn("unchanged", result.stdout)
                    self.assertEqual((displays.pane, displays.tab, displays.workspace), (row.name,) * 3)
                    self.assertEqual(staff.by_id(row.id), row)
                    self.assertEqual(self.snapshot(), before)
                    commands = list(displays.commands)
                    rerun = self.run_command(row.name, row.name)
                self.assert_success(rerun)
                self.assertEqual(rerun.stdout.strip(), "unchanged")
                self.assertEqual(displays.commands, commands)
                self.assertEqual(self.snapshot(), before)

    def test_document_rename_updates_a_wrapped_location_without_reactivating_its_row(self) -> None:
        row = self.production_row()
        _ = staff.set_doc(row.id, staff.WrappedDoc("natedev", self.doc))
        self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.new_doc), "--to-branch", NEW))
        retained = staff.by_id(row.id)
        assert retained is not None
        self.assertEqual((retained.id, retained.name, retained.parent, retained.doc),
                         (row.id, NEW, row.parent, staff.WrappedDoc("natedev", self.new_doc)))
        before = self.snapshot()
        self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.new_doc), "--to-branch", NEW))
        self.assertEqual(self.snapshot(), before)

    def test_enrolled_document_rename_recovers_on_the_same_staff_id(self) -> None:
        with saved_fixture(self.root) as restore:
            for form in ("new", "migrated"):
                for stage in ("complete", "before staff", "after staff"):
                    with self.subTest(form=form, stage=stage):
                        restore()
                        with mock.patch.dict(os.environ, self.env, clear=True):
                            self.check_admitted_document_rename(form, stage)

    def test_retry_after_doc_move_updates_the_live_doc_on_the_same_staff_id(self) -> None:
        cases = tuple(("legacy", stage) for stage in ("complete", "before staff", "after staff",
                                                      "before move", "atomic source save", "missing receipt"))
        with saved_fixture(self.root) as restore:
            for form, stage in (*cases, ("legacy alias", "after staff")):
                with self.subTest(form=form, stage=stage):
                    restore()
                    with mock.patch.dict(os.environ, self.env, clear=True):
                        self.check_admitted_document_rename(form, stage)
            for legacy, collision in ((False, ""), (True, ""),
                                      (False, "source tracked"), (False, "source removed")):
                with self.subTest(legacy=legacy, collision=collision):
                    restore()
                    if collision:
                        self.write(self.new_doc, "An unrelated production document.\n")
                        _ = self.git("add", "--", str(self.new_doc))
                        _ = self.git("commit", "-m", "Keep a separate document")
                        self.doc.unlink()
                        if collision == "source removed":
                            _ = self.git("rm", "--cached", "--", str(self.doc))
                        before = self.snapshot()
                        refused = self.run_command(OLD, NEW, "--to-doc", str(self.new_doc), "--to-branch", NEW)
                        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
                        self.assertIn("destination already exists", refused.stderr)
                        self.assertEqual(self.snapshot(), before)
                        continue
                    legacy_files: dict[Path, bytes] = {}
                    if legacy:
                        owner = self.production_row()
                        for name in ("rename.json", "rename_unit.json"):
                            path = self.state / owner.id / name
                            self.write(path, '{"done": false, "step": 7, "old": "obsolete"}\n')
                            legacy_files[path] = path.read_bytes()
                    row = self.production_row()
                    _ = staff.set_doc(row.id, staff.LiveDoc("natedev", self.doc))
                    with mock.patch.object(staff, "set_doc", side_effect=OSError("stopped after doc move")):
                        interrupted = self.run_command(OLD, NEW, "--to-doc", str(self.new_doc), "--to-branch", NEW)
                    self.assertIn("anomaly: document_move: stopped after doc move", interrupted.stderr)
                    self.assertFalse(self.doc.exists())
                    self.assertTrue(self.new_doc.is_file())
                    retained = staff.by_id(row.id)
                    assert retained is not None
                    self.assertEqual(retained.doc, staff.LiveDoc("natedev", self.doc))
                    self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.new_doc), "--to-branch", NEW))
                    renamed = staff.by_id(row.id)
                    assert renamed is not None
                    self.assertEqual(renamed.doc, staff.LiveDoc("natedev", self.new_doc))
                    before = self.snapshot()
                    self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.new_doc), "--to-branch", NEW))
                    self.assertEqual(self.snapshot(), before)
                    self.assertEqual({path: path.read_bytes() for path in legacy_files}, legacy_files)

    def check_admitted_document_rename(self, form: str, stage: str) -> None:
        owner = self.production_row()
        legacy = self.doc
        source, destination = legacy, self.new_doc
        machine = remote.local_machine()
        folder = production_admission.admission_folder()
        receipt = folder / f"{owner.id}.json"
        if form in ("new", "legacy alias") or stage == "missing receipt":
            receipt.unlink()
        if form == "legacy alias":
            alias = source.parent / "alias" / ".." / source.name
            (source.parent / "alias").mkdir()
            owner = staff.set_doc(owner.id, staff.LiveDoc(machine, alias))
            write_legacy_receipt(owner.id)
            form = "legacy"
        if stage == "missing receipt":
            self.check_rename_refuses_without_receipt(owner, destination)
            return
        if form != "legacy":
            _ = self.git("switch", "-c", "main")
            integration = self.root / "integration"
            _ = self.git("worktree", "add", str(integration), OLD)
            source = legacy.with_name("old-production-live.md")
            destination = self.new_doc.with_name("new-production-live.md")
            log = self.checkout / "production.log"
            self.write(log, "Fixture LOG.\n")
            excludes = self.checkout / ".git/info/exclude"
            with excludes.open("a", encoding="utf-8") as output:
                for path in (source, log):
                    _ = output.write(f"\n/{path.relative_to(self.checkout).as_posix()}\n")
            self.write(source, legacy.read_text()
                       + f"- **Repository:** `{self.checkout}`\n"
                       + f"- **{MERGE_CHECKOUT_FIELD}:** `{integration}`\n")
            with finished_move_receipt(receipt, source) if form == "migrated" else nullcontext():
                owner = staff.set_doc(owner.id, staff.LiveDoc(machine, source))
            if form == "new":
                production_admission.require_admission(read_production(owner))

        binding = staff.LiveDoc(machine, destination)
        rename = (OLD, NEW, "--to-doc", str(destination), "--to-branch", OLD)
        if stage in ("before move", "atomic source save"):
            prepare = production_admission.prepare_document_rebind

            def stop_before_move(row: staff.StaffRow, target: production_admission.DocumentBinding) -> None:
                prepare(row, target)
                raise OSError("Stopped before moving the document")

            with mock.patch.object(production_admission, "prepare_document_rebind", side_effect=stop_before_move):
                interrupted = self.run_command(*rename)
            self.assertIn("Stopped before moving the document", interrupted.stderr)
            self.assertTrue(source.is_file())
            self.assertFalse(destination.exists())
            self.assertIn('"pending"', receipt.read_text())
            if stage == "atomic source save":
                write_text_atomic(source, source.read_text() + "\nAn edit before the rename.\n")
        elif stage != "complete":
            set_doc = staff.set_doc

            def interrupt(identity: staff.StaffId, doc: staff.LiveDoc, *, expected: staff.LiveDoc) -> staff.StaffRow:
                self.assertIn('"pending"', receipt.read_text())
                if stage == "after staff":
                    _ = set_doc(identity, doc, expected=expected)
                raise OSError("Stopped during document publication")

            with mock.patch.object(staff, "set_doc", side_effect=interrupt):
                interrupted = self.run_command(*rename)
            self.assertIn("Stopped during document publication", interrupted.stderr)
            self.assertFalse(source.exists())
            self.assertTrue(destination.is_file())
            current = staff.by_id(owner.id)
            assert current is not None
            self.assertEqual(current.doc, binding if stage == "after staff" else owner.doc)

        content = (source if source.exists() else destination).read_bytes()
        result = self.run_command(*rename)
        self.assert_success(result)
        self.assertNotIn("anomaly: document_move", result.stderr)
        renamed = staff.by_id(owner.id)
        assert renamed is not None
        self.assertEqual(renamed.doc, binding)
        self.assertNotIn('"pending"', receipt.read_text())
        self.assertFalse(source.exists())
        self.assertEqual(destination.read_bytes(), content)
        self.check_renamed_document_admission(renamed)

        unrelated = self.checkout / "docs/plans/unrelated.md"
        self.write(unrelated, self.production_doc())
        for rejected in (staff.LiveDoc(machine, unrelated),
                         staff.LiveDoc(remote.other_machine(), destination)):
            with self.assertRaisesRegex(staff.StaffRefused, "requires a prepared move"):
                _ = staff.set_doc(owner.id, rejected)
            self.assertEqual(staff.by_id(owner.id), renamed)
        uncaptured = fixture_member("showrunner", name="uncaptured", doc=staff.LiveDoc(machine, unrelated))
        with self.assertRaisesRegex(Refusal, "this showrunner has no admission receipt"):
            production_admission.require_admission(read_production(uncaptured))

    def check_rename_refuses_without_receipt(self, owner: staff.StaffRow, destination: Path) -> None:
        document = self.doc.read_bytes()
        index = (self.git("ls-files", "--stage"), self.git("rev-parse", "HEAD"))
        refused = self.run_command(OLD, NEW, "--to-doc", str(destination), "--to-branch", NEW)
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn("requires an admission receipt", refused.stderr)
        current = staff.by_id(owner.id)
        assert current is not None
        self.assertEqual(current, owner)
        binding = staff.LiveDoc(remote.local_machine(), destination)
        with self.assertRaisesRegex(staff.StaffRefused, "requires an admission receipt"):
            production_admission.prepare_document_rebind(current, binding)
        with self.assertRaisesRegex(staff.StaffRefused, "requires an admission receipt"):
            _ = production_admission.complete_document_rebind(current, binding)
        self.assertEqual(self.doc.read_bytes(), document)
        self.assertFalse(destination.exists())
        self.assertEqual((self.git("ls-files", "--stage"), self.git("rev-parse", "HEAD")), index)

    def check_renamed_document_admission(self, owner: staff.StaffRow) -> None:
        production = read_production(owner)
        lines = production.doc.read_text().splitlines()
        with mock.patch.object(production_lifecycle, "checkout_ready", side_effect=RuntimeError("Admission passed")):
            for operation in ("load", "open"):
                with self.subTest(operation=operation), self.assertRaisesRegex(RuntimeError, "Admission passed"):
                    if operation == "load":
                        production_lifecycle.load(production, lines, False, None)
                    else:
                        production_lifecycle.open_production(production, lines)
        with (mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": owner.current_session}),
              mock.patch.object(agents_log, "append"),
              mock.patch.object(update_registration, "resolve_production_paths", side_effect=RuntimeError("Admission passed")),
              self.assertRaisesRegex(RuntimeError, "Admission passed")):
            update_registration.register(production)

    def production_row(self) -> staff.StaffRow:
        return next(row for row in staff.find(kind="showrunner") if row.name == OLD)

    def test_bare_showrunner_name_renames_the_showrunner_and_keeps_its_id(self) -> None:
        row = self.production_row()
        row = staff.rename(row.id, "old-pr")
        _ = self.git("branch", "-m", "old-provision")
        log = read_production(row).log
        write_text_atomic(log, "Keep this log entry.\n")
        result = self.run_command("old-pr", NEW)
        self.assert_success(result)
        self.assertNotIn("Suggested", result.stdout)
        self.assertEqual(staff.by_id(row.id), replace(row, former_names=(*row.former_names, row.name), name=NEW, showrunner_log=self.renamed_log))
        self.assertFalse(log.exists())
        self.assertEqual(read_production(row.id).log.read_text(), "Keep this log entry.\n")
        self.assertTrue(self.doc.is_file())
        self.assertFalse(self.new_doc.exists())
        self.assertEqual(self.git("branch", "--show-current"), "old-provision")

    def test_showrunner_rename_suggests_a_document_and_branch_before_writes(self) -> None:
        row = self.production_row()
        before = self.file_versions()
        result = self.run_rename()
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        document, branch, command = result.stdout.splitlines()
        self.assertEqual(document, f"Suggested document {self.new_doc}")
        self.assertEqual(branch, f"Suggested branch {NEW}")
        self.assertEqual(shlex.split(command), ["agents", "rename", OLD, NEW, "--to-doc", str(self.new_doc),
                                                "--to-branch", NEW])
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(self.file_versions(), before)

        self.assert_success(self.run_command(*shlex.split(command)[2:]))
        self.assertEqual(staff.by_id(row.id), replace(row, former_names=(*row.former_names, row.name), name=NEW, showrunner_log=self.renamed_log,
                                                    doc=replace(row.doc, path=self.new_doc)))
        self.assertFalse(self.doc.exists())
        self.assertTrue(self.new_doc.is_file())
        self.assertEqual(self.git("branch", "--show-current"), NEW)
        self.assertEqual(self.git("branch", "--list", OLD), "")

    def test_showrunner_rename_suggests_the_live_integration_branch(self) -> None:
        _ = self.git("switch", "-c", "main")
        integration = self.root / "integration"
        branch = "merge-notes_notes.noteshare"
        _ = self.git("worktree", "add", "-b", branch, str(integration))
        source = self.doc.with_name("shared production-live.md")
        self.write(source, self.production_doc() + f"- **{MERGE_CHECKOUT_FIELD}:** `{integration}`\n")
        row = fixture_member("showrunner", name="notes", doc=staff.LiveDoc(remote.local_machine(), source))
        before = self.file_versions()

        result = self.run_command(str(row.id), NEW)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        document, branch_line, command = result.stdout.splitlines()
        self.assertEqual(document, f"Suggested document {source}")
        self.assertEqual(branch_line, "Suggested branch merge-new_new.noteshare")
        self.assertEqual(shlex.split(command), ["agents", "rename", row.id, NEW, "--to-doc", str(source),
                                                "--to-branch", "merge-new_new.noteshare"])
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(self.file_versions(), before)

    def test_showrunner_rename_carries_the_list_and_its_next_number(self) -> None:
        self.check_review_list_rename("move")

    def test_showrunner_rename_joins_two_review_lists(self) -> None:
        self.check_review_list_rename("join")

    def test_showrunner_rename_without_a_review_list_keeps_the_folder_empty(self) -> None:
        self.check_review_list_rename("absent")

    def check_review_list_rename(self, action: str) -> None:
        folder = self.root / "change-review"
        folder.mkdir()
        environment = {"CHANGE_REVIEW_DIR": str(folder), "REVIEW_LINKS_ROOT": str(self.root / "review-links"),
                       "NEXT_STATE_DIR": str(self.root / "next"), "SCRATCH_HOLDS": str(self.root / "holds.json")}
        with mock.patch.dict(os.environ, {**self.env, **environment}, clear=True):
            source = change_review.list_file(OLD)
            target = change_review.list_file(NEW)
            before = change_review.skeleton(source, self.doc, change_review.today()).replace(
                "\n\n## Reviewed", "\n| C20 | Kept change | 2026-11-01 | Read it |\n\n## Reviewed")
            if action != "absent":
                _ = source.write_text(before)
            if action == "join":
                _ = target.write_text(change_review.skeleton(target, self.doc, change_review.today()).replace(
                    "\n\n## Reviewed", "\n| C1 | Joined change | 2026-11-01 | Read it |\n\n## Reviewed"))
            _ = self.doc.write_text(self.doc.read_text() + f"\n- **Change review:** `{source}`\n")
            self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.doc), "--to-branch", OLD,
                                                 **environment))
            self.assertFalse(source.exists())
            if action == "absent":
                self.assertEqual(list(folder.iterdir()), [])
                return
            content = target.read_text()
            self.assertIn(f"showrunner: {NEW}\n", content)
            self.assertIn(f"# {NEW} showrunner: changes to review\n", content)
            self.assertIn("| C20 | Kept change |", content)
            recovered = list(folder.glob(source.name + ".backup-*"))
            if action == "join":
                self.assertIn("| C1 | Joined change |", content)
                self.assertEqual([path.read_text() for path in recovered], [before])
            else:
                self.assertEqual(recovered, [])
            record = staff.snapshot()
            self.assertEqual(change_review.list_path(self.doc, record=record), target)
            rows = change_review.append_rows(target, pictured_changes([change_review.Visible("Next", "Read", "See")]),
                                             change_review.today(), "", self.doc, record=record)
            self.assertEqual([change_review.row_id(row) for row in rows], ["C21"])

    def test_taken_staff_name_refuses_before_sources_change(self) -> None:
        _ = fixture_member("showrunner", name=NEW)
        before = self.snapshot()
        failed = self.run_rename()
        self.assertEqual(failed.returncode, 2, failed.stderr)
        self.assertIn("StaffRefused", failed.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_missing_staff_member_refuses_before_sources_change(self) -> None:
        row = self.production_row()
        self.forget_rows(row.id, *(unit.id for unit in staff.snapshot().find(kind="unit", parent=row.id)))
        before = self.snapshot()
        failed = self.run_rename()
        self.assertEqual(failed.returncode, 2, failed.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_document_move_reruns_after_git_move_loses_its_index_update(self) -> None:
        row = self.production_row()
        failed = self.run_command(OLD, NEW, "--to-doc", str(self.new_doc), "--to-branch", NEW, wrapper=FAIL_GIT_MOVE_INDEX)
        self.assertIn("simulated git mv index failure", failed.stderr)
        self.assertFalse(self.doc.exists())
        self.assertTrue(self.new_doc.exists())
        self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.new_doc), "--to-branch", NEW))
        production_docs = [path for path in self.git("ls-files").splitlines()
                           if path.endswith("-production.md")]
        self.assertEqual(production_docs, ["docs/plans/new-production.md"])
        renamed = staff.by_id(row.id)
        assert renamed is not None
        self.assertEqual(renamed.doc, staff.LiveDoc("natedev", self.new_doc))

    def test_document_move_recovery_keeps_partial_staging(self) -> None:
        source = self.doc.relative_to(self.checkout).as_posix()
        destination = self.new_doc.relative_to(self.checkout).as_posix()
        staged = self.doc.read_bytes() + b"\nThe staged document edit.\n"
        working = staged + b"\nThe unstaged document edit.\n"
        _ = self.doc.write_bytes(staged)
        _ = self.git("add", "--", source)
        staged_blob = self.git("rev-parse", f":{source}")
        _ = self.doc.write_bytes(working)

        failed = self.run_command(OLD, NEW, "--to-doc", str(self.new_doc),
                                  "--to-branch", NEW, wrapper=FAIL_GIT_MOVE_INDEX)
        self.assertIn("simulated git mv index failure", failed.stderr)
        self.assertEqual(self.new_doc.read_bytes(), working)
        self.assertEqual(self.git("rev-parse", f":{source}"), staged_blob)

        self.assert_success(self.run_command(OLD, NEW,
            "--to-doc", str(self.new_doc), "--to-branch", NEW))
        self.assertEqual(self.git("rev-parse", f":{destination}"), staged_blob)
        self.assertEqual(self.new_doc.read_bytes(), working)
        self.assertEqual(self.git("ls-files", "--", source), "")

    def test_document_move_reruns_after_the_index_source_is_removed(self) -> None:
        row = self.production_row()
        failed = self.run_command(OLD, NEW, "--to-doc", str(self.new_doc),
                                  "--to-branch", NEW, wrapper=FAIL_GIT_MOVE_INDEX)
        self.assertIn("simulated git mv index failure", failed.stderr)
        git = unit_move.git

        def interrupted(checkout: Path, *arguments: str) -> str:
            result = git(checkout, *arguments)
            if arguments[0] == "rm":
                raise OSError("stopped after index removal")
            return result

        with mock.patch.object(unit_move, "git", side_effect=interrupted):
            interrupted_move = self.run_command(OLD, NEW,
                "--to-doc", str(self.new_doc), "--to-branch", NEW)
        self.assertIn("stopped after index removal", interrupted_move.stderr)
        self.assertEqual(self.git("ls-files", "--", "docs/plans/old-production.md", "docs/plans/new-production.md"),
                         "docs/plans/new-production.md")
        self.assert_success(self.run_command(OLD, NEW,
            "--to-doc", str(self.new_doc), "--to-branch", NEW))
        self.assertEqual(self.git("ls-files", "--", "docs/plans/old-production.md", "docs/plans/new-production.md"),
                         "docs/plans/new-production.md")
        renamed = staff.by_id(row.id)
        assert renamed is not None
        self.assertEqual(renamed.doc, staff.LiveDoc("natedev", self.new_doc))
        before = self.file_versions()
        self.assert_success(self.run_command(OLD, NEW,
            "--to-doc", str(self.new_doc), "--to-branch", NEW))
        self.assertEqual(self.file_versions(), before)

    def test_document_move_keeps_the_blob_indexed_before_source_removal(self) -> None:
        source = self.doc.relative_to(self.checkout).as_posix()
        destination = self.new_doc.relative_to(self.checkout).as_posix()
        staged = self.doc.read_bytes() + b"\nThe staged document edit.\n"
        working = staged + b"\nThe unstaged document edit.\n"
        _ = self.doc.write_bytes(staged)
        self.doc.chmod(0o755)
        _ = self.git("add", "--", source)
        source_entry = self.git("ls-files", "-s", "--", source).split()[:3]
        _ = self.doc.write_bytes(working)
        failed = self.run_command(OLD, NEW, "--to-doc", str(self.new_doc),
                                  "--to-branch", NEW, wrapper=FAIL_GIT_MOVE_INDEX)
        self.assertIn("simulated git mv index failure", failed.stderr)
        git = unit_move.git

        def interrupted(checkout: Path, *arguments: str) -> str:
            if arguments[0] == "rm":
                raise OSError("stopped before source index removal")
            return git(checkout, *arguments)

        with mock.patch.object(unit_move, "git", side_effect=interrupted):
            interrupted_move = self.run_command(OLD, NEW,
                "--to-doc", str(self.new_doc), "--to-branch", NEW)
        self.assertIn("stopped before source index removal", interrupted_move.stderr)
        self.assertEqual(self.git("ls-files", "-s", "--", destination).split()[:3], source_entry)
        self.assertEqual(self.git("ls-files", "-s", "--", source).split()[:3], source_entry)
        self.assertEqual(self.new_doc.read_bytes(), working)
        self.assert_success(self.run_command(OLD, NEW,
            "--to-doc", str(self.new_doc), "--to-branch", NEW))
        self.assertEqual(self.git("ls-files", "-s", "--", destination).split()[:3], source_entry)
        self.assertEqual(self.new_doc.read_bytes(), working)
        self.assertEqual(self.git("ls-files", "--", source), "")


    def test_invalid_optional_move_name_leaves_no_journal_and_allows_a_corrected_request(self) -> None:
        row = self.production_row()
        before = self.file_versions()
        failed = self.run_command(OLD, "../escape",
                                  "--to-doc", str(self.new_doc), "--to-branch", NEW)
        self.assertNotEqual(failed.returncode, 0, failed.stdout + failed.stderr)
        self.assertFalse((self.state / row.id / "rename.json").exists())
        self.assertEqual(self.file_versions(), before)
        self.assert_success(self.run_command(OLD, NEW,
            "--to-doc", str(self.new_doc), "--to-branch", NEW))
        self.assertTrue(self.new_doc.exists())

    def test_document_edits_after_journaling_are_kept_and_the_move_finishes(self) -> None:
        row = self.production_row()
        legacy = self.state / row.id / "rename.json"
        self.write(legacy, '{"done": true}\n')
        legacy_bytes = legacy.read_bytes()
        with mock.patch.object(staff, "rename", side_effect=OSError("stopped after journal")):
            interrupted = self.run_command(OLD, NEW,
                "--to-doc", str(self.new_doc), "--to-branch", NEW)
        self.assertNotEqual(interrupted.returncode, 0)
        self.assertTrue((self.state / row.id / "rename.json").exists())
        content = self.doc.read_bytes() + b"\nA new document edit.\n"
        _ = self.doc.write_bytes(content)
        result = self.run_command(OLD, NEW,
            "--to-doc", str(self.new_doc), "--to-branch", NEW)
        self.assert_success(result)
        self.assertTrue(self.new_doc.exists(), result.stderr)
        self.assertEqual(self.new_doc.read_bytes(), content)
        self.assertFalse(self.doc.exists())
        self.assertEqual(legacy.read_bytes(), legacy_bytes)
        self.assertEqual(result.stderr, "")
        renamed = staff.by_id(row.id)
        assert renamed is not None
        self.assertEqual(renamed.doc, staff.LiveDoc("natedev", self.new_doc))
        self.assertEqual(self.git("branch", "--show-current"), NEW)
        before = self.file_versions()
        self.assert_success(self.run_command(OLD, NEW,
            "--to-doc", str(self.new_doc), "--to-branch", NEW))
        self.assertEqual(self.file_versions(), before)

    def test_unit_reference_cannot_move_an_existing_showrunners_document(self) -> None:
        row = self.production_row()
        unit = fixture_member("unit", name="requested", parent=row.id)
        before = self.file_versions()
        result = self.run_command(unit.id, row.name,
            "--to-doc", str(self.new_doc), "--to-branch", NEW)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("not a showrunner", result.stderr)
        self.assertEqual(self.file_versions(), before)
        self.assertEqual(staff.by_id(row.id), row)

    def file_versions(self) -> dict[Path, tuple[bytes, int]]:
        return {path: (path.read_bytes(), path.stat().st_mtime_ns)
                for path in self.root.rglob("*") if path.is_file() and path.name != "herdr.jsonl"}

    def test_rename_changes_the_row_session_tab_and_workspace_without_a_move(self) -> None:
        row = self.production_row()
        record = sessions.SessionRecord(sessionId=row.current_session, name=OLD, pid=998041,
            procStart="probe-generation", updatedAt=1, formerNames=[], tmux="", entrypoint="cli", messagingSocketPath="")
        path = self.root / "state/sessions/998041.json"
        self.write(path, json.dumps(record))
        document = self.doc.read_bytes(), self.doc.stat().st_mtime_ns
        branch = self.git("branch", "--show-current")
        tip = self.git("rev-parse", "HEAD")
        displays = support.RenameDisplays(row)
        displays.pane = displays.tab = displays.workspace = OLD
        with (displays.installed(), mock.patch.object(sessions, "running_session", return_value=True),
              mock.patch.object(session_records, "running_session", return_value=True)):
            self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.doc), "--to-branch", branch))
        self.assertEqual(staff.by_id(row.id), replace(row, former_names=(*row.former_names, row.name), name=NEW, showrunner_log=self.renamed_log))
        self.assertEqual((displays.pane, displays.tab, displays.workspace), (NEW,) * 3)
        self.assertEqual(json.loads(path.read_text())["name"], NEW)
        self.assertEqual((self.doc.read_bytes(), self.doc.stat().st_mtime_ns), document)
        self.assertFalse(self.new_doc.exists())
        self.assertEqual((self.git("branch", "--show-current"), self.git("rev-parse", "HEAD")), (branch, tip))

    def test_same_name_is_unchanged_when_every_name_agrees(self) -> None:
        row = self.production_row()
        record = sessions.SessionRecord(sessionId=row.current_session, name=row.name, pid=998041,
            procStart="probe-generation", updatedAt=1, formerNames=[], tmux="", entrypoint="cli", messagingSocketPath="")
        self.write(self.root / "state/sessions/998041.json", json.dumps(record))
        displays = support.RenameDisplays(row)
        displays.pane = displays.tab = displays.workspace = row.name
        before = self.file_versions()
        with (displays.installed(), mock.patch.object(sessions, "running_session", return_value=True),
              mock.patch.object(session_records, "running_session", return_value=True)):
            result = self.run_command(row.name, row.name)
        self.assert_success(result)
        self.assertEqual(result.stdout.strip(), "unchanged")
        self.assertEqual(displays.commands, [])
        self.assertEqual(self.file_versions(), before)

    def test_to_doc_sets_the_row_after_the_file_move_and_keeps_the_document_text(self) -> None:
        row = self.production_row()
        content = self.doc.read_bytes()
        set_doc = staff.set_doc

        def publish(identity: staff.StaffId, doc: staff.LiveDoc | staff.WrappedDoc, *,
                    expected: production_admission.DocumentBinding) -> staff.StaffRow:
            self.assertEqual(identity, row.id)
            self.assertFalse(self.doc.exists())
            self.assertEqual(self.new_doc.read_bytes(), content)
            current = staff.by_id(identity)
            assert current is not None
            self.assertEqual(current.doc, row.doc)
            return set_doc(identity, doc, expected=expected)

        with mock.patch.object(staff, "set_doc", side_effect=publish) as published:
            self.assert_success(self.run_command(OLD, NEW,
                "--to-doc", str(self.new_doc), "--to-branch", NEW))
        published.assert_called_once_with(row.id, staff.LiveDoc("natedev", self.new_doc), expected=row.doc)
        self.assertEqual(staff.by_id(row.id), replace(row, former_names=(*row.former_names, row.name), name=NEW, showrunner_log=self.renamed_log,
                                                    doc=staff.LiveDoc("natedev", self.new_doc)))
        self.assertEqual(self.git("branch", "--show-current"), NEW)
        before = self.file_versions()
        self.assert_success(self.run_command(OLD, NEW,
            "--to-doc", str(self.new_doc), "--to-branch", NEW))
        self.assertEqual(self.file_versions(), before)


    def test_finished_rename_rerun_changes_no_bytes_or_times(self) -> None:
        row = self.production_row()
        displays = support.RenameDisplays(row)
        displays.pane = displays.tab = displays.workspace = OLD
        with displays.installed():
            self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.doc), "--to-branch", OLD))
            before = self.file_versions()
            commands = list(displays.commands)
            result = self.run_rename()
        self.assert_success(result)
        self.assertEqual(result.stdout.strip(), "unchanged")
        self.assertEqual(self.file_versions(), before)
        self.assertEqual(displays.commands, commands)


    def test_rename_preserves_staff_stores_and_parent_relationships(self) -> None:
        row = self.production_row()
        child = fixture_member("showrunner", name="child", parent=row.id)
        listed = self.root / "lists/change-review - old.md"
        rows = ["| # | Change | Merged | How to check | Production |",
                "| --- | --- | --- | --- | --- |",
                f"| C1 | own | m | try | {row.id} |",
                f"| C2 | child's | m | try | {child.id} |",
                f"| C3 | root's | m | try | {row.id} |"]
        self.write(listed, "\n".join(rows) + "\n")
        pins = self.home / ".local/state/next"
        question = {"current": f"{row.id}: first",
                    "ended": {f"{row.id}: earlier": "2026-10-27T01:00:00"},
                    "moved": ["oldish: kept"]}
        pin = pins / f"question-{row.id}.json"
        aggregate = pins / f"next-{row.id}-all-below.json"
        self.write(pin, json.dumps(question))
        self.write(aggregate, json.dumps({"current": "C1", "source": "change-old"}))
        bevy = self.home / ".local/state/bevy-upgrade"
        watch = bevy / f"{row.id}.json"
        lock = bevy / f"{row.id}.lock"
        job = self.notifier / f"bevy-upgrade-{row.id}/conf"
        self.write(watch, json.dumps({"staff_id": row.id, "entries": 3}))
        self.write(lock, "")
        self.write(job, f"EVERY=240\nRUN=py bevy_upgrade.py --staff-id {row.id} check --scheduled\n"
                       + f"FROM=bevy-upgrade-{row.id}\n")
        run = self.root / "runs/current/progress_history_state.json"
        self.write(run, json.dumps({"owner_staff_id": row.id}))
        fixed = {path: (path.read_bytes(), path.stat().st_mtime_ns)
                 for path in (listed, pin, aggregate, watch, lock, job, run)}
        displays = support.RenameDisplays(row)
        with displays.installed():
            self.assert_success(self.run_command(OLD, NEW, "--to-doc", str(self.doc), "--to-branch", OLD))
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in fixed}, fixed)
        self.assertEqual(json.loads(pin.read_text()), question)
        self.assertEqual(json.loads(aggregate.read_text()), {"current": "C1", "source": "change-old"})
        for content in rows[2:]:
            self.assertIn(content, listed.read_text())
        self.assertEqual(json.loads(watch.read_text()), {"staff_id": row.id, "entries": 3})
        self.assertEqual(lock.read_text(), "")
        self.assertIn(f"--staff-id {row.id} check", job.read_text())
        self.assertIn(f"FROM=bevy-upgrade-{row.id}\n", job.read_text())
        self.assertEqual(json.loads(run.read_text()), {"owner_staff_id": row.id})
        self.assertEqual(staff.by_id(row.id), replace(row, former_names=(*row.former_names, row.name), name=NEW, showrunner_log=self.renamed_log))
        self.assertEqual(staff.by_id(child.id), child)
        self.assertEqual(child.parent, staff.ReportsTo(row.id))

    def test_invalid_staff_name_refuses_without_writes(self) -> None:
        before = self.snapshot()
        result = self.run_rename("../escape")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("../escape", result.stdout + result.stderr)
        self.assertEqual(self.snapshot(), before)


    def test_document_move_ignores_an_incomplete_legacy_staged_blob(self) -> None:
        row = self.production_row()
        failed = self.run_command(OLD, NEW, "--to-doc", str(self.new_doc),
                                  "--to-branch", NEW, wrapper=FAIL_GIT_MOVE_INDEX)
        self.assertIn("simulated git mv index failure", failed.stderr)
        journal = self.state / row.id / "rename.json"
        with saved_fixture(self.root) as restore:
            for blob in ({}, {"mode": 100644, "object_id": "blob"},
                         {"mode": "100644", "object_id": 7},
                         {"mode": "", "object_id": ""}, None):
                with self.subTest(blob=blob):
                    restore()
                    self.write(journal, json.dumps({"staged_blob": blob}))
                    legacy = journal.read_bytes()
                    self.assert_success(self.run_command(OLD, NEW,
                        "--to-doc", str(self.new_doc), "--to-branch", NEW))
                    self.assertEqual(journal.read_bytes(), legacy)
                    self.assertEqual(staff.by_id(row.id), replace(row, former_names=(*row.former_names, row.name), name=NEW, showrunner_log=self.renamed_log,
                        doc=staff.LiveDoc("natedev", self.new_doc)))
                    before = self.file_versions()
                    self.assert_success(self.run_command(OLD, NEW,
                        "--to-doc", str(self.new_doc), "--to-branch", NEW))
                    self.assertEqual(self.file_versions(), before)

    def test_document_move_plan_is_proved_before_the_row_changes(self) -> None:
        row = self.production_row()
        rename = staff.rename
        plan = shutdown.rename_plan
        document = self.doc.read_bytes()
        requests: list[shutdown.RenamePlan] = []

        def read_plan(old: str, new: str, *, to_doc: str = "", to_branch: str = "") -> shutdown.RenamePlan:
            request = plan(old, new, to_doc=to_doc, to_branch=to_branch)
            requests.append(request)
            return request

        def rename_row(identity: staff.StaffId, name: str, *, showrunner_log: staff.ShowrunnerLog) -> staff.StaffRow:
            self.assertEqual(len(requests), 1)
            request = requests[0]
            self.assertEqual(request.member.id, row.id)
            self.assertIsInstance(request.move, shutdown.DocBranchMove)
            assert isinstance(request.move, shutdown.DocBranchMove)
            self.assertEqual(request.move.source, self.doc)
            self.assertEqual(request.move.destination, self.new_doc)
            self.assertEqual(request.move.branch, NEW)
            self.assertFalse((self.state / row.id / "rename.json").exists())
            self.assertEqual(staff.by_id(row.id), row)
            self.assertEqual(self.doc.read_bytes(), document)
            self.assertFalse(self.new_doc.exists())
            self.assertEqual(self.git("branch", "--show-current"), OLD)
            return rename(identity, name, showrunner_log=showrunner_log)

        with (mock.patch.object(shutdown, "rename_plan", side_effect=read_plan),
              mock.patch.object(staff, "rename", side_effect=rename_row) as renamed):
            self.assert_success(self.run_command(OLD, NEW,
                "--to-doc", str(self.new_doc), "--to-branch", NEW))
        renamed.assert_called_once_with(row.id, NEW, showrunner_log=self.renamed_log)


@final
class ProductionRenameBranchTests(support.ProductionRenameFixture):
    def test_a_merge_branch_not_named_for_the_production_is_kept(self) -> None:
        _ = self.git("branch", "-m", "merge-main")
        _ = self.git("branch", OLD)
        _ = self.git("push", "origin", "merge-main")
        tip = self.git("rev-parse", "HEAD")
        document = self.doc.read_bytes(), self.doc.stat().st_mtime_ns
        suggestion = self.run_rename()
        self.assertEqual(suggestion.returncode, 3, suggestion.stdout + suggestion.stderr)
        self.assertIn(f"Suggested document {self.new_doc}\n", suggestion.stdout)
        self.assertIn("Suggested branch merge-main\n", suggestion.stdout)
        owner = next(row for row in staff.find(kind="showrunner") if row.name == OLD)
        _ = staff.rename(owner.id, "legacy")
        self.assert_success(self.run_command("legacy", NEW))
        self.assertEqual(self.git("branch", "--show-current"), "merge-main")
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", f"refs/heads/{NEW}"), "")
        self.assertEqual(self.git("ls-remote", "origin", f"refs/heads/{NEW}"), "")
        self.assertEqual(self.git("rev-parse", "HEAD"), tip)
        self.assertEqual(self.git("rev-parse", "merge-main"), self.git("rev-parse", "origin/merge-main"))
        self.assertEqual((self.doc.read_bytes(), self.doc.stat().st_mtime_ns), document)
        self.assertFalse(self.new_doc.exists())
        self.assertEqual(self.git("rev-parse", OLD), tip)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/old"), f"{tip}\trefs/heads/old")


@final
class ProductionRenameRerunTests(ProductionRenameFixture):
    def test_rename_rerun(self) -> None:
        self.env.update(GIT_AUTHOR_DATE="2026-10-29T12:00:00Z", GIT_COMMITTER_DATE="2026-10-29T12:00:00Z")
        owner = next(row for row in staff.find(kind="showrunner") if row.name == OLD)
        _ = staff.rename(owner.id, "legacy")
        write_text_atomic(self.checkout / "production.log", "The log survives a staff write interruption.\n")
        rename = ("legacy", NEW)
        with saved_fixture(self.root) as restore:
            self.assert_success(self.run_command(*rename))
            expected = self.outcome()
            for after in (False, True):
                with self.subTest(after=after):
                    restore()

                    with stop_at_staff_write("rename", after=after):
                        failed = self.run_command(*rename)
                    self.assertNotEqual(failed.returncode, 0)
                    self.assertIn("stopped at staff step", failed.stderr)
                    self.assert_success(self.run_command(*rename))
                    self.assertEqual(self.outcome(), expected)
                    finished = self.run_command(*rename)
                    self.assert_success(finished)
                    self.assertIn("unchanged", finished.stdout)
                    self.assertEqual(self.outcome(), expected)

    def outcome(self) -> tuple[dict[str, bytes], str, str, str]:
        return (final_files(self.root), self.git("show-ref"), self.git("status", "--porcelain"),
                self.git("--git-dir", str(self.origin), "show-ref"))


@final
class UnitRenameTests(UnitRenameFixture):
    send_rename_notice = staticmethod(shutdown.rename_send_notice)

    @override
    def setUp(self) -> None:
        super().setUp()
        bind_private_run_roots(self, self.root)
        _ = self.enterContext(mock.patch.object(shutdown, "rename_send_notice"))

    def test_unit_name_alias_migrates_workers_without_a_folder_or_branch_move(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        folder = self.rust / "claude-demo-alpha"
        worker = fixture_worker("demo-alpha-review", row.id)
        backend = FolderSessionFixture(row, live=True)
        with (backend.installed(), RenameDisplays(row).installed(),
              mock.patch.object(herdr.Herdr, "agents", return_value=[])):
            result = self.invoke(["rename", "alpha", "alpha-unit"])
        self.assert_ok(result)
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(staff.by_id(worker.id), replace(worker, name="review"))
        self.assertIsNone(unit_move.pending_rename(row.id))
        self.assertTrue(folder.is_dir())
        self.assertFalse(folder.with_name("claude-demo-alpha-unit").exists())
        self.assertEqual(self.git("branch", "--show-current", cwd=folder), "demo-alpha")
        self.assertEqual((backend.starts, backend.stops), ([], []))

    def test_rename_refuses_the_reserved_suffix_in_the_plan_and_apply(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        path = f"demo/{row.name}-unit"
        before = file_versions(self.root)
        self.assertEqual(shutdown.rename_plan(path, row.name).member, row)
        with self.subTest(stage="plan"):
            with self.assertRaisesRegex(staff.StaffRefused, "^unit name 'x-unit' must not end in -unit$"):
                _ = shutdown.rename_plan(path, "x-unit")
            self.assertEqual(file_versions(self.root), before)
        with self.subTest(stage="apply"):
            result = self.rename(old=f"{row.name}-unit", new="x-unit")
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (2, "", "StaffRefused: unit name 'x-unit' must not end in -unit\n"))
            self.assertEqual(file_versions(self.root), before)

    def test_explicit_branch_change_keeps_the_staff_row(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        folder = self.rust / "claude-demo-alpha"
        branch = "cargo-liner-handler"
        result = self.invoke(["rename", "alpha", "alpha", "--to-branch", branch])
        self.assert_ok(result)
        self.assertEqual(self.git("branch", "--show-current", cwd=folder), branch)
        self.assertEqual(staff.by_id(row.id), row)

    def test_rename_replaces_the_old_suffix_when_it_also_matches_the_new_name(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        row = staff.rename(row.id, "demo-alpha")
        folder = self.rust / "claude-demo-alpha"
        destination = self.rust / "claude-alpha"
        _ = self.git("branch", "-m", "topic-demo-alpha", cwd=folder)

        with FolderSessionFixture(row, live=False).installed(), RenameDisplays(row).installed():
            result = self.invoke(["rename", str(row.id), "alpha"])

        self.assert_ok(result)
        self.assertEqual(result.stderr, "")
        self.assertFalse(folder.exists())
        self.assertEqual(self.git("branch", "--show-current", cwd=destination), "alpha")
        self.assertEqual(staff.by_id(row.id), replace(row, name="alpha", former_names=(*row.former_names, row.name),
            worktree=staff.PresentWorktree("natedev", destination)))

    def test_review_push_uses_an_explicit_refspec_for_the_move_and_retry(self) -> None:
        from scripts.production import unit_move

        folder = self.rust / "claude-demo-alpha"
        branch = "cargo-liner-handler"
        with saved_fixture(self.root) as restore:
            for recovering in (False, True):
                with self.subTest(recovering=recovering):
                    restore()
                    _ = self.git("config", "remote.origin.push", f"refs/heads/{branch}:refs/heads/unwanted")
                    if recovering:
                        _ = self.git("branch", "-m", branch, cwd=folder)
                    git = unit_move.git
                    pushes: list[tuple[str, ...]] = []

                    def record(checkout: Path, *arguments: str) -> str:
                        if arguments[:1] == ("push",):
                            pushes.append(arguments)
                        return git(checkout, *arguments)

                    with mock.patch.object(unit_move, "git", side_effect=record):
                        result = self.invoke(["rename", "alpha", "alpha", "--to-branch", branch])
                    self.assert_ok(result)
                    self.assertEqual(pushes, [("push", "--set-upstream", "origin", f"{branch}:refs/heads/{branch}")])
                    self.assertEqual(self.git("--git-dir", str(self.origin), "rev-parse", branch),
                                     self.git("rev-parse", "HEAD", cwd=folder))
                    self.assertEqual(self.git("--git-dir", str(self.origin), "for-each-ref", "refs/heads/unwanted"), "")

    def test_name_change_pushes_the_rule_branch(self) -> None:
        folder = self.rust / "claude-demo-alpha"
        tip = self.git("rev-parse", "HEAD", cwd=folder)
        self.assert_ok(self.rename())
        destination = self.rust / "claude-demo-gamma"
        self.assertEqual(self.git("branch", "--show-current", cwd=destination), "gamma")
        self.assertEqual(self.git("--git-dir", str(self.origin), "rev-parse", "gamma"), tip)
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "@{upstream}", cwd=destination), "origin/gamma")
        self.assertEqual(self.git("--git-dir", str(self.origin), "rev-parse", "demo-alpha"), tip)

    def test_to_branch_keeps_the_unit_name_folder_and_live_session(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        folder = self.rust / "claude-demo-alpha"
        tip = self.git("rev-parse", "HEAD", cwd=folder)
        self.write(self.home / f".claude/projects/fixture/{row.current_session}.jsonl", "{}\n")
        session = FolderSessionFixture(row, live=True)
        with session.installed(), RenameDisplays(row).installed():
            self.assert_ok(self.invoke(["rename", "alpha", "alpha", "--to-branch", "cargo-liner-handler"]))
        self.assertEqual(staff.by_id(row.id), row)
        self.assertTrue(folder.is_dir())
        self.assertEqual(self.git("branch", "--show-current", cwd=folder), "cargo-liner-handler")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=folder), tip)
        self.assertEqual(self.git("--git-dir", str(self.origin), "rev-parse", "cargo-liner-handler"), tip)
        self.assertEqual(session.stops, [])
        self.assertEqual(session.starts, [])
        self.assertTrue(session.live)

    def test_to_branch_with_a_name_change_moves_the_folder_suffix_and_preserves_work(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        folder = self.rust / "claude-demo-alpha"
        destination = self.rust / "claude-demo-gamma"
        tip = self.git("rev-parse", "HEAD", cwd=folder)
        self.write(folder / "draft.md", "Keep the draft.\n")
        self.assert_ok(self.invoke(["rename", "alpha", "gamma", "--to-branch", "cargo-liner-handler"]))
        renamed = staff.by_id(row.id)
        assert renamed is not None
        self.assertEqual((renamed.name, renamed.worktree), ("gamma", staff.PresentWorktree("natedev", destination)))
        self.assertFalse(folder.exists())
        self.assertEqual((destination / "draft.md").read_text(), "Keep the draft.\n")
        self.assertEqual(self.git("branch", "--show-current", cwd=destination), "cargo-liner-handler")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=destination), tip)
        self.assertEqual(self.git("--git-dir", str(self.origin), "rev-parse", "cargo-liner-handler"), tip)


    def test_to_branch_refuses_an_existing_target_for_units_and_showrunners(self) -> None:
        for arguments in (["alpha", "alpha"], ["demo", "demo", "--to-doc", str(self.doc)]):
            with self.subTest(arguments=arguments):
                before = file_versions(self.root)
                result = self.invoke(["rename", *arguments, "--to-branch", "demo-mul-add"])
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("branch already exists: demo-mul-add", result.stderr)
                self.assertEqual(file_versions(self.root), before)

    def test_to_branch_and_suffix_rename_reruns_finish_an_interrupted_push(self) -> None:
        from scripts.production import unit_move

        with saved_fixture(self.root) as restore:
            for name, branch, options in (("alpha", "cargo-liner-handler", ["--to-branch", "cargo-liner-handler"]),
                                          ("gamma", "cargo-liner-handler", ["--to-branch", "cargo-liner-handler"]),
                                          ("gamma", "gamma", [])):
                with self.subTest(name=name, branch=branch):
                    restore()
                    row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
                    displays = RenameDisplays(row)
                    arguments = ["rename", "alpha", name, *options]
                    git = unit_move.git

                    def interrupted(checkout: Path, *arguments: str) -> str:
                        if arguments[:1] == ("push",):
                            raise OSError("The push stopped.")
                        return git(checkout, *arguments)

                    with displays.installed():
                        with mock.patch.object(unit_move, "git", side_effect=interrupted):
                            failed = self.invoke(arguments)
                        self.assertNotEqual(failed.returncode, 0)
                        self.assertIn("The push stopped.", failed.stderr)
                        destination = self.rust / f"claude-demo-{name}"
                        self.assertEqual(self.git("branch", "--show-current", cwd=destination), branch)
                        self.assert_ok(self.invoke(arguments))
                        self.assertEqual(self.git("--git-dir", str(self.origin), "rev-parse", branch),
                                         self.git("rev-parse", "HEAD", cwd=destination))
                        before = file_versions(self.root)
                        rerun = self.invoke(arguments)
                        self.assert_ok(rerun)
                        self.assertEqual(rerun.stdout.strip(), "unchanged")
                        self.assertEqual(file_versions(self.root), before)

    def test_to_branch_does_not_allow_a_unit_document_move(self) -> None:
        before = file_versions(self.root)
        result = self.invoke(["rename", "alpha", "alpha", "--to-doc", str(self.doc)])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--to-doc is only for showrunners", result.stderr)
        self.assertEqual(file_versions(self.root), before)

    def test_bare_unit_name_renames_the_unit_folder_and_branch(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        with RenameDisplays(row).installed():
            self.assert_ok(self.invoke(["rename", "alpha", "gamma"]))
        renamed = staff.by_id(row.id)
        assert renamed is not None
        self.assertEqual(renamed.name, "gamma")
        self.assertEqual(renamed.worktree, staff.PresentWorktree("natedev", self.rust / "claude-demo-gamma"))
        self.assertEqual(self.git("branch", "--show-current", cwd=self.rust / "claude-demo-gamma"), "gamma")

    def test_rename_waits_for_a_named_output_and_keeps_a_held_numbered_copy(self) -> None:
        self.assert_managed_unit_rename(hold_numbered_copy=True)

    def test_idle_rename_moves_the_worktree_and_existing_output(self) -> None:
        self.assert_managed_unit_rename(hold_numbered_copy=False)

    def test_rename_keeps_the_row_and_checkout_when_the_destination_prefix_is_held(self) -> None:
        self.assert_managed_unit_rename(hold_numbered_copy=False, hold_destination=True)

    def assert_managed_unit_rename(self, *, hold_numbered_copy: bool, hold_destination: bool = False) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        source_root, build_root = self.home / "worktrees", self.root / "build"
        self.write(Path(self.env["CONF_DIR"]) / "build_folders.conf",
                   f"roots.workspace={source_root}\nroots.build={build_root}\nroots.scratch={self.root / 'scratch'}\n"
                   + "# range: 0..1\nlocks.probe_wait_seconds=0\n"
                   + "# range: 0.001..1\nlocks.probe_retry_seconds=0.01\n")
        self.env["WORKTREES_STATE_DIR"] = str(self.root / "worktree-records")
        source = source_root / "origin/alpha/director"
        source.parent.mkdir(parents=True)
        _ = self.git("worktree", "move", str(self.rust / "claude-demo-alpha"), str(source))
        _ = self.git("branch", "-m", "alpha-director", cwd=source)
        other = source.with_name("review")
        _ = self.git("worktree", "add", "-b", "alpha-review", str(other))
        output = build_root / "origin/alpha"
        self.write(output / "director/artifact", "director")
        self.write(output / "review/artifact", "review")
        with mock.patch.dict(os.environ, self.env, clear=True):
            with build_copies.take_copy(self.checkout, "HEAD", showrunner="demo", unit="alpha",
                                       work="rename", purpose="fixture") as copy:
                self.assertEqual(copy.path, output / "1")
                copy_git = git_files.at(copy.path).git_dir
                self.write(copy.path / "target/artifact", "numbered copy")
        copy_lock = output / "1.lock"
        for checkout in (source, other):
            (checkout / "target").symlink_to(output / checkout.name)
        alias = source_root / "alpha-legacy"
        internal = source.with_name("legacy")
        internal.symlink_to(source, target_is_directory=True)
        alias.symlink_to(internal, target_is_directory=True)
        with mock.patch.dict(os.environ, self.env):
            record = worktrees.new_record(source, "alpha-director", worktree_records.main_checkout(source), "base",
                                          "alpha", "demo")
            worktrees.write_record(replace(record, layout=worktrees.output_record("origin", "alpha", "director")))
            identity = worktrees.FolderIdentity.read(source)
            for former, target, stage in ((internal, source, worktrees.MoveStage.PLANNED),
                                          (alias, internal, worktrees.MoveStage.FINISHED)):
                moved = worktrees.WorktreeMove(former, target, "origin", "alpha", "director",
                                               worktrees.MoveOutput.LIVE_UNIT)
                worktrees.write_move(worktrees.MoveJournal(
                    moved, identity, identity, "", git_files.at(source).git_dir, (), stage))
        row = staff.set_worktree(row.id, staff.PresentWorktree("natedev", source), expected=row.worktree)
        destination = source_root / "origin/gamma/director"
        new_output = build_root / "origin/gamma"
        if hold_destination:
            before = staff.by_id(row.id)
            journal = unit_move.rename_move_path(row.id)
            notice = shutdown.rename_notice_path(row.id)
            with mock.patch.dict(os.environ, self.env, clear=True):
                names = build_folders.publication_names((destination.parent,))
                with build_folders.hold_publication_names(names), RenameDisplays(row).installed():
                    blocked = Context().run(self.invoke, ["rename", "alpha", "gamma"])
            self.assertNotEqual(blocked.returncode, 0, blocked.stdout + blocked.stderr)
            self.assertIn("publication name is held", blocked.stderr)
            self.assertEqual(staff.by_id(row.id), before)
            self.assertFalse(journal.exists())
            self.assertFalse(notice.exists())
            self.assertTrue(source.is_dir())
            self.assertFalse(destination.exists())
            self.assertEqual((source / "target").readlink(), output / "director")
            self.assertEqual((other / "target").readlink(), output / "review")
            self.assertEqual(internal.readlink(), source)
            self.assertEqual(alias.readlink(), internal)
            return
        finish_rename = unit_move.finish_rename

        def finish_with_lock(current: staff.StaffRow, pending: unit_move.PendingRename) -> bool:
            journal = unit_move.rename_move_path(current.id)
            self.assertTrue(journal.is_file())
            finished = finish_rename(current, pending)
            self.assertTrue(finished)
            self.assertFalse(journal.exists())
            with self.assertRaises(BlockingIOError), build_folders.unit_allocation_lock(output, exclusive=False):
                self.fail("Copy allocation acquired the old unit lock during rename.")
            return finished

        with (RenameDisplays(row).installed(),
              mock.patch.object(unit_move, "finish_rename", side_effect=finish_with_lock) as finish):
            if hold_numbered_copy:
                with (output / "director.lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    blocked = self.invoke(["rename", "alpha", "gamma"])
                    self.assertEqual(blocked.returncode, 1)
                    self.assertIn("Rerun when idle", blocked.stderr)
                    self.assertTrue(source.is_dir())
                    self.assertFalse(new_output.exists())
                    self.assertTrue((copy.path / "target/artifact").is_file())
            with copy_lock.open("r+") as lock:
                if hold_numbered_copy:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = self.invoke(["rename", "alpha", "gamma"])
            self.assert_ok(result)
            self.assertIn(f"kept for a manual removal list: {copy.path}", result.stderr)
            finish.assert_called_once()
        renamed = staff.by_id(row.id)
        assert renamed is not None
        self.assertEqual(renamed.worktree, staff.PresentWorktree("natedev", destination))
        self.assertFalse(os.path.lexists(source.parent))
        self.assertEqual((copy.path / "target/artifact").read_text(), "numbered copy")
        self.assertTrue(copy_lock.is_file())
        self.assertTrue((output / "1.lease.json").is_file())
        self.assertFalse((output / "director").exists())
        self.assertFalse((output / "review").exists())
        self.assertEqual(self.git("branch", "--show-current", cwd=destination), "gamma")
        moved_review = destination.with_name("review")
        self.assertEqual(self.git("branch", "--show-current", cwd=moved_review), "alpha-review")
        for checkout in (destination, moved_review):
            self.assertEqual((checkout / "target").readlink(), new_output / checkout.name)
            self.assertEqual((checkout / "target/artifact").read_text(), checkout.name)
        self.assertFalse(os.path.lexists(destination.with_name(internal.name)))
        self.assertEqual(alias.readlink(), internal)
        self.assertFalse((new_output / "1").exists())
        self.assertFalse((new_output / copy_lock.name).exists())
        self.assertEqual(git_files.at(copy.path).git_dir, copy_git)
        with mock.patch.dict(os.environ, self.env):
            self.assertEqual(worktree_records.read_record(worktree_records.record_file(destination)).branch, "gamma")
            self.assertEqual(worktree_records.resolve_saved_path(internal), destination)
            self.assertEqual(worktree_records.resolve_saved_path(alias), destination)
            self.assertEqual(worktrees.worktree_output(destination),
                             worktrees.output_record("origin", "gamma", "director"))
            self.assertFalse(worktree_records.record_file(source).exists())

    def test_bare_unit_rename_rerun_keeps_the_callers_unit_and_leaves_the_foreign_unit_unchanged(self) -> None:
        parent = next(row for row in staff.find(kind="showrunner") if row.name == "demo")
        own = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        foreign_parent = fixture_member("showrunner", name="foreign")
        foreign = fixture_member("unit", name="alpha", parent=foreign_parent.id)
        self.env["CLAUDE_CODE_SESSION_ID"] = parent.current_session
        with RenameDisplays(own).installed():
            self.assert_ok(self.invoke(["rename", "alpha", "gamma"]))
            before = final_files(self.root)
            rerun = self.invoke(["rename", "alpha", "gamma"])
            self.assert_ok(rerun)
            self.assertEqual(rerun.stdout.strip(), "unchanged")
            self.assertEqual(final_files(self.root), before)
        renamed = staff.by_id(own.id)
        assert renamed is not None
        self.assertEqual(renamed.name, "gamma")
        self.assertEqual(staff.by_id(foreign.id), foreign)

    def test_bare_unit_rename_selects_the_unit_of_a_codex_showrunner(self) -> None:
        parent = next(row for row in staff.find(kind="showrunner") if row.name == "demo")
        own = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        foreign_parent = fixture_member("showrunner", name="foreign")
        foreign = fixture_member("unit", name="alpha", parent=foreign_parent.id)
        self.env.update({"CODEX_THREAD_ID": parent.current_session, "CLAUDE_CODE_SESSION_ID": ""})
        with RenameDisplays(own).installed():
            self.assert_ok(self.invoke(["rename", "alpha", "gamma"]))
        renamed = staff.by_id(own.id)
        assert renamed is not None
        self.assertEqual(renamed.name, "gamma")
        self.assertEqual(staff.by_id(foreign.id), foreign)

    def test_bare_unit_name_with_two_matches_outside_the_caller_requires_a_path(self) -> None:
        caller = next(row for row in staff.find(kind="showrunner") if row.name == "demo")
        for name in ("first", "second"):
            parent = fixture_member("showrunner", name=name)
            _ = fixture_member("unit", name="duplicate", parent=parent.id)
        self.env["CLAUDE_CODE_SESSION_ID"] = caller.current_session
        before = final_files(self.root)
        result = self.invoke(["rename", "duplicate", "renamed"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("duplicate: several rows match; use showrunner/name or the staff id", result.stderr)
        self.assertEqual(final_files(self.root), before)

    def test_same_name_repairs_displays_with_an_unfilled_worktree(self) -> None:
        parent = next(row for row in staff.find(kind="showrunner") if row.name == "demo")
        row = fixture_member("unit", name="unfilled", parent=parent.id)
        displays = RenameDisplays(row)
        with displays.installed():
            result = self.rename(row.name, row.name)
        self.assert_ok(result)
        self.assertEqual((displays.pane, displays.tab), (row.name,) * 2)
        self.assertEqual(staff.by_id(row.id), row)

    def test_same_name_repairs_the_current_session_name_without_moving(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        row = staff.update_current_session(row.current_session, staff.native_id(fixture_runtime_id("unit-session-after-clear")))
        record = sessions.SessionRecord(sessionId=row.current_session, name="previous", pid=998041,
            procStart="probe-generation", updatedAt=1, formerNames=[], tmux="", entrypoint="cli", messagingSocketPath="")
        path = self.root / "state/sessions/998041.json"
        self.write(path, json.dumps(record))
        displays = RenameDisplays(row)
        displays.pane = displays.tab = row.name
        before = final_files(self.root)
        with (displays.installed(), mock.patch.object(sessions, "running_session", return_value=True),
              mock.patch.object(session_records, "running_session", return_value=True)):
            self.assert_ok(self.rename(row.name, row.name))
            self.assertEqual(json.loads(path.read_text())["name"], row.name)
            settled = path.read_bytes(), path.stat().st_mtime_ns
            rerun = self.rename(row.name, row.name)
        self.assert_ok(rerun)
        self.assertEqual(rerun.stdout.strip(), "unchanged")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), settled)
        self.assertEqual(staff.by_id(row.id), row)
        self.assertEqual(final_files(self.root), before)

    def test_same_name_repairs_each_display_without_moving_the_worktree(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        row = staff.update_current_session(row.current_session, staff.native_id(fixture_runtime_id("unit-after-clear")))
        for field in ("pane", "tab"):
            with self.subTest(field=field):
                displays = RenameDisplays(row)
                displays.pane = displays.tab = row.name
                setattr(displays, field, "previous")
                before = final_files(self.root)
                with displays.installed():
                    result = self.rename(row.name, row.name)
                    self.assert_ok(result)
                    self.assertNotIn("unchanged", result.stdout)
                    self.assertEqual((displays.pane, displays.tab), (row.name, row.name))
                    self.assertEqual(staff.by_id(row.id), row)
                    self.assertEqual(final_files(self.root), before)
                    commands = list(displays.commands)
                    rerun = self.rename(row.name, row.name)
                self.assert_ok(rerun)
                self.assertEqual(rerun.stdout.strip(), "unchanged")
                self.assertEqual(displays.commands, commands)
                self.assertEqual(final_files(self.root), before)

    def test_rename_continues_when_the_removed_worktree_is_absent(self) -> None:
        with saved_fixture(self.root) as restore:
            for branch in (staff.ParkedBranch("demo-alpha"), staff.BranchUnrecorded()):
                with self.subTest(branch=branch), ExitStack() as scope:
                    _ = scope.callback(restore)
                    _ = scope.enter_context(mock.patch.object(pane_reader.HerdrReader, "panes", return_value=[]))
                    row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
                    source = self.rust / "claude-demo-alpha"
                    _ = self.git("worktree", "remove", str(source))
                    _ = staff.set_worktree(row.id, staff.RemovedWorktree("natedev", source, branch), expected=row.worktree)
                    result = self.rename()
                    self.assert_ok(result)
                    destination = self.rust / "claude-demo-gamma"
                    renamed = staff.by_id(row.id)
                    assert renamed is not None
                    self.assertEqual((renamed.name, renamed.worktree),
                                     ("gamma", staff.RemovedWorktree("natedev", destination, branch)))
                    self.assertFalse(destination.exists())
                    self.assertIn(f"anomaly: folder is absent: {destination}", result.stderr.splitlines())
                    self.assertIsNone(unit_move.pending_rename(row.id))
                    before = final_files(self.root)
                    retry = self.rename()
                    self.assert_ok(retry)
                    self.assertEqual(retry.stdout.strip(), "unchanged")
                    self.assertEqual(retry.stderr, "")
                    self.assertEqual(final_files(self.root), before)
                    result = self.invoke(["rename", str(row.id), "omega"])
                    self.assert_ok(result)
                    destination = self.rust / "claude-demo-omega"
                    renamed = staff.by_id(row.id)
                    assert renamed is not None
                    self.assertEqual((renamed.name, renamed.worktree),
                                     ("omega", staff.RemovedWorktree("natedev", destination, branch)))
                    self.assertFalse(destination.exists())
                    self.assertIsNone(unit_move.pending_rename(row.id))
                    moved = self.rust / "moved-omega"
                    arguments = ["move-folder", "--unit", str(row.id), "--to", str(moved)]
                    result = invoke_cli(unit_move, lambda: unit_move.main(arguments), arguments, self.env, self.checkout)
                    self.assert_ok(result)
                    self.assertEqual(staff.by_id(row.id), replace(renamed,
                        worktree=staff.RemovedWorktree("natedev", moved, branch)))
                    self.assertFalse(moved.exists())
                    self.assertIsNone(unit_move.pending_rename(row.id))

    def test_worktree_rename_updates_a_removed_location_without_reactivating_its_row(self) -> None:
        with saved_fixture(self.root) as restore:
            for branch in (staff.BranchUnrecorded(), staff.ParkedBranch("demo-alpha")):
                with self.subTest(branch=branch):
                    restore()
                    row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
                    source, destination = self.rust / "claude-demo-alpha", self.rust / "claude-demo-gamma"
                    _ = staff.set_worktree(row.id, staff.RemovedWorktree("natedev", source, branch), expected=row.worktree)
                    self.assert_ok(self.rename())
                    retained = staff.by_id(row.id)
                    assert retained is not None
                    self.assertEqual((retained.id, retained.name, retained.parent, retained.worktree),
                                     (row.id, "gamma", row.parent, staff.RemovedWorktree(
                                         "natedev", destination, staff.ParkedBranch("gamma"))))
                    before = final_files(self.root)
                    self.assert_ok(self.rename())
                    self.assertEqual(final_files(self.root), before)

    def test_a_retry_after_git_move_sets_the_new_staff_path_and_keeps_config_bytes_and_identity(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        source = self.rust / "claude-demo-alpha"
        destination = self.rust / "claude-demo-gamma"
        _ = staff.set_worktree(row.id, staff.PresentWorktree("natedev", source), expected=row.worktree)
        config = unit_config.UnitConfig(unit_config.PlanFile(Path("docs/plans/alpha.md")),
                                        unit_config.AppPort(8123), ("nightly",))
        _ = unit_config.write(source, config)
        data = (source / ".unit.toml").read_bytes()
        with mock.patch.object(staff, "set_worktree", side_effect=SystemExit(91)):
            interrupted = self.rename()
        self.assertNotEqual(interrupted.returncode, 0, interrupted.stdout + interrupted.stderr)
        self.assertFalse(source.exists())
        self.assertTrue(destination.is_dir())
        retained = staff.by_id(row.id)
        assert retained is not None
        self.assertEqual(retained.worktree, staff.PresentWorktree("natedev", source))
        self.assert_ok(self.rename())
        renamed = staff.by_id(row.id)
        assert renamed is not None
        self.assertEqual((renamed.name, renamed.parent, renamed.worktree),
                         ("gamma", row.parent, staff.PresentWorktree("natedev", destination)))
        self.assertEqual((destination / ".unit.toml").read_bytes(), data)
        self.assertEqual(self.git("check-ignore", ".unit.toml", cwd=destination), ".unit.toml")
        before = final_files(self.root)
        self.assert_ok(self.rename())
        self.assertEqual(final_files(self.root), before)

    def test_retry_after_staff_publication_keeps_the_settled_worktree(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        destination = staff.PresentWorktree("natedev", self.rust / "claude-demo-gamma")
        publish = staff.set_worktree

        def interrupted(identity: staff.StaffId, value: staff.PresentWorktree | staff.RemovedWorktree, *,
                        expected: staff.PresentWorktree | staff.RemovedWorktree | staff.WorktreeUnfilled) -> staff.StaffRow:
            self.assertEqual(expected, row.worktree)
            _ = publish(identity, value, expected=expected)
            raise SystemExit(91)

        with mock.patch.object(staff, "set_worktree", side_effect=interrupted):
            stopped = self.rename()
        self.assertNotEqual(stopped.returncode, 0, stopped.stderr)
        current = staff.by_id(row.id)
        assert current is not None
        self.assertEqual(current.worktree, destination)
        self.assert_ok(self.rename())
        current = staff.by_id(row.id)
        assert current is not None
        self.assertEqual(current.worktree, destination)
        before = final_files(self.root)
        self.assert_ok(self.rename())
        self.assertEqual(final_files(self.root), before)

    def test_rename_unit_preserves_staff_and_worker_identity(self) -> None:
        row = next(row for row in staff.snapshot().find(kind="unit") if row.name == "alpha")
        worker = fixture_member("worker", name="impl1", parent=row.id)
        identity = row.id
        with saved_fixture(self.root) as restore:
            for running, followup in ((False, ""), (True, ""), (True, "pending folder move"),
                                      (True, "custom branch pending folder move"),
                                      (True, "custom branch staff id retry"),
                                      (True, "custom branch lost recovery"),
                                      (True, "long former name pending folder move"),
                                      (False, "old notice before staff rename"),
                                      (False, "new notice before staff rename"),
                                      (False, "rename again with pending notice"),
                                      (False, "first notice timeout"),
                                      (False, "document rename after promotion")):
                with self.subTest(running=running, followup=followup), ExitStack() as scope:
                    restore()
                    current = staff.by_id(identity)
                    assert current is not None
                    row = current
                    folder = self.rust / "claude-demo-alpha"
                    destination = self.rust / "claude-demo-gamma"
                    original_branch = "demo-alpha"
                    final_branch = "gamma"
                    if followup == "long former name pending folder move":
                        original = folder
                        folder = original.with_name("claude-demo-alpha-foo")
                        _ = self.git("worktree", "move", str(original), str(folder))
                        row = staff.set_worktree(row.id, staff.PresentWorktree("natedev", folder), expected=row.worktree)
                        row = staff.rename(row.id, "alpha-foo")
                        original_branch = "demo-alpha-foo"
                        _ = self.git("branch", "-m", original_branch, cwd=folder)
                    if followup in {"custom branch pending folder move", "custom branch staff id retry",
                                    "custom branch lost recovery"}:
                        original_branch = "feature"
                        _ = self.git("branch", "-m", original_branch, cwd=folder)
                    if followup.endswith("pending folder move"):
                        staging = "staging-foo" if row.name == "alpha-foo" else "staging-alpha"
                        moved = folder.with_name(staging)
                        _ = self.git("worktree", "move", str(folder), str(moved))
                        row = staff.set_worktree(row.id, staff.PresentWorktree("natedev", moved), expected=row.worktree)
                        folder = moved
                        destination = folder.with_name("staging-foo" if row.name == "alpha-foo" else "staging-gamma")
                    if followup.endswith("notice before staff rename"):
                        fields: dict[str, object] = {"key": "private-notice", "pending": [str(row.id), str(worker.id)]}
                        if followup.startswith("new"):
                            fields["attempted"] = False
                        else:
                            fields.update(name="gamma", old_name=row.name)
                        self.write(self.state / row.id / "rename-notices.json", json.dumps(fields))
                    live = {row.id, worker.id} if running else set[staff.StaffId]()
                    stopped: list[staff.StaffId] = []
                    started: list[staff.StaffId] = []
                    messages: list[tuple[str, str, str]] = []
                    accepted: set[tuple[str, str]] = set()
                    attempted: list[str] = []
                    original_run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

                    def observe(members: Iterable[staff.StaffRow], record: staff.StaffSnapshot) -> list[staff.StaffRow]:
                        del record
                        return [member for member in members if member.id in live]

                    def stop(member: staff.StaffRow, client: herdr.Herdr) -> bool:
                        del client
                        stopped.append(member.id)
                        live.discard(member.id)
                        return True

                    def start(member: staff.StaffRow, record: staff.StaffSnapshot, client: herdr.Herdr) -> str:
                        del record, client
                        started.append(member.id)
                        live.add(member.id)
                        return "probe-pane"

                    def capture_transport(command: list[str], *arguments: object, **options: object) -> subprocess.CompletedProcess[str]:
                        if command[:2] == session_send.send_argv(urgent=False):
                            recipient = command[command.index("--to") + 1]
                            attempted.append(recipient)
                            if followup in {"first notice timeout", "rename again with pending notice"} and len(attempted) == 1:
                                raise subprocess.TimeoutExpired(command, 0.1)
                            delivery = recipient, command[command.index("--key") + 1]
                            if delivery in accepted:
                                return subprocess.CompletedProcess(command, 0, "SKIPPED: duplicate key\n", "")
                            accepted.add(delivery)
                            text = options.get("input")
                            self.assertIsInstance(text, str)
                            messages.append((command[command.index("--to") + 1], str(text),
                                             command[command.index("--from") + 1]))
                            return subprocess.CompletedProcess(command, 0, "SENT: private fixture\n", "")
                        return original_run(command, *arguments, **options)

                    _ = scope.enter_context(mock.patch.object(restart, "live_members",
                        side_effect=observe))
                    _ = scope.enter_context(mock.patch.object(restart, "stop_row", side_effect=stop))
                    _ = scope.enter_context(mock.patch.object(restart, "start_row", side_effect=start))
                    _ = scope.enter_context(mock.patch.object(shutdown, "rename_send_notice", self.send_rename_notice))
                    _ = scope.enter_context(mock.patch.object(subprocess, "run", side_effect=capture_transport))
                    displays = RenameDisplays(row)
                    _ = scope.enter_context(displays.installed())
                    _ = scope.enter_context(mock.patch.object(herdr.Herdr, "agents", return_value=[]))
                    commands: list[subprocess.Popen[bytes]] = []
                    if running:
                        process = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
                                                   cwd=folder, stdin=subprocess.PIPE)
                        _ = scope.callback(process.communicate, timeout=TEST_HANG_GUARD_SECS)
                        commands.append(process)
                    reference = (str(row.id) if followup in {"custom branch staff id retry", "custom branch lost recovery"}
                                 else row.name)
                    result = self.invoke(["rename", reference, "gamma"])
                    self.assert_ok(result)
                    if running:
                        self.assertEqual(stopped, [])
                        self.assertEqual(started, [])
                        self.assertIsNone(commands[0].poll())
                        self.assertEqual({message[0] for message in messages}, {str(row.id), str(worker.id)})
                        self.assertEqual(len(messages), 2)
                        self.assertTrue(all("gamma" in message[1] for message in messages), messages)
                        self.assertTrue(all(message[2] == "agents rename" for message in messages), messages)
                        self.assertIn("folder and branch", result.stdout)
                        self.assertEqual(staff.by_id(row.id), replace(row, name="gamma", former_names=(*row.former_names, row.name)))
                        self.assertEqual(self.git("branch", "--show-current", cwd=folder), original_branch)
                        self.assertEqual((displays.pane, displays.tab), ("gamma", "gamma"))
                        _ = commands[0].communicate(timeout=TEST_HANG_GUARD_SECS)
                        if followup == "custom branch staff id retry":
                            retry = self.invoke(["rename", str(row.id), "gamma"])
                            self.assert_ok(retry)
                            self.assertEqual(retry.stdout.splitlines()[-1], "done")
                            self.assertEqual((stopped, started), ([], []))
                        elif followup == "custom branch lost recovery":
                            path = unit_move.rename_move_path(row.id)
                            saved = unit_move.json_object(unit_move.read_json(path))
                            fields = dict(saved)
                            del fields["source_branch"]
                            unit_move.write_json(path, fields)
                            retry = self.invoke(["rename", str(row.id), "gamma"])
                            self.assertEqual(retry.returncode, 1)
                            self.assertIn("the pending rename record is invalid", retry.stderr)
                            self.assertIn(str(path), retry.stderr)
                            self.assertNotIn("unchanged", retry.stdout)
                            self.assertEqual(staff.by_id(row.id), replace(row, name="gamma", former_names=(*row.former_names, row.name)))
                            self.assertTrue(folder.is_dir())
                            self.assertFalse(destination.exists())
                            self.assertEqual(self.git("branch", "--show-current", cwd=folder), "feature")
                            unit_move.write_json(path, saved)
                            self.assert_ok(self.invoke(["rename", str(row.id), "gamma"]))
                            self.assertEqual((stopped, started), ([], []))
                        elif followup.endswith("pending folder move"):
                            reference = row.name if followup != "pending folder move" else str(row.id)
                            self.assert_ok(self.invoke(["rename", reference, "gamma"]))
                        else:
                            self.assert_ok(self.rename())
                        if destination != folder:
                            self.assertEqual(len(messages), 4)
                            self.assertCountEqual([recipient for recipient, _, _ in messages[2:]],
                                                  [str(row.id), str(worker.id)])
                            for _, text, sender in messages[2:]:
                                self.assertEqual(sender, "agents rename")
                                self.assertIn(str(folder), text)
                                self.assertIn(str(destination), text)
                                self.assertNotIn("Continue the current work", text)
                        else:
                            self.assertEqual(len(messages), 2)
                    self.assertEqual(staff.snapshot().by_id(row.id), staff.StaffRow(
                        row.id, "unit", "gamma", row.parent, current_session=row.id,
                        worktree=staff.PresentWorktree("natedev", destination), doc=row.doc,
                        unit_type=staff.UnitDetails("direct"), former_names=(*row.former_names, row.name)))
                    self.assertEqual(staff.snapshot().by_id(worker.id), worker)
                    self.assertEqual(self.git("branch", "--show-current", cwd=destination), final_branch)
                    if followup == "rename again with pending notice":
                        self.assertEqual([message[0] for message in messages], [str(worker.id)])
                        self.assert_ok(self.invoke(["rename", str(row.id), "omega"]))
                        self.assertEqual({message[0] for message in messages if "omega" in message[1]},
                                         {str(row.id), str(worker.id)})
                        self.assertEqual(len(messages), 3)
                        settled = self.invoke(["rename", str(row.id), "omega"])
                        self.assertEqual((settled.returncode, settled.stdout, settled.stderr),
                                         (0, "unchanged\n", "1 worker name unchanged: no qualified prefix for omega\n"))
                        self.assertEqual(len(messages), 3)
                        continue
                    if followup == "first notice timeout":
                        self.assertEqual([message[0] for message in messages], [str(worker.id)])
                        self.assertIn("anomaly:", result.stderr)
                        self.assertIn(str(row.id), result.stderr)
                        self.assertEqual(len(result.stderr.splitlines()), 1)
                        self.assert_ok(self.rename())
                        self.assertEqual([message[0] for message in messages], [str(worker.id), str(row.id)])
                    rerun = self.rename()
                    self.assertEqual((rerun.returncode, rerun.stdout, rerun.stderr),
                                     (0, "unchanged\n", "1 worker name unchanged: no qualified prefix for gamma\n"))
                    if followup == "document rename after promotion":
                        self.assertIsInstance(row.parent, staff.ReportsTo)
                        assert isinstance(row.parent, staff.ReportsTo)
                        document = destination / "docs/plans/alpha.md"
                        self.write(document, document.read_text() + "\n".join((
                            "", "## Production Context", "",
                            f"- **Merge branch:** `{final_branch}`", "",
                        )))
                        content = document.read_bytes()
                        promoted = staff.promote_unit(row.id, name="gamma", parent=row.parent.id,
                            doc=staff.LiveDoc("natedev", document),
                            showrunner_log=staff.ShowrunnerLog(Path("production.log")))
                        with mock.patch.dict(os.environ, self.env, clear=True):
                            write_legacy_receipt(promoted.id)
                        new_document = document.with_name("omega.md")
                        moved = self.invoke(["rename", str(promoted.id), "omega", "--to-doc", str(new_document),
                                             "--to-branch", "promoted-omega"])
                        self.assert_ok(moved)
                        self.assertEqual(staff.by_id(row.id), replace(promoted, former_names=(*promoted.former_names, promoted.name), name="omega",
                            showrunner_log=staff.ShowrunnerLog(Path("omega-log.log")),
                            doc=staff.LiveDoc("natedev", new_document)))
                        self.assertEqual(new_document.read_bytes(), content)
                        self.assertEqual(self.git("branch", "--show-current", cwd=destination), "promoted-omega")

    def test_uncommitted_work_between_phases_also_keeps_the_tip(self) -> None:
        worktree = self.rust / "claude-demo-alpha"
        tip = self.git("rev-parse", "HEAD", cwd=worktree)
        self.write(worktree / "draft.md", "a new file\n")
        self.assert_ok(self.rename())
        new = self.rust / "claude-demo-gamma"
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=new), tip)
        self.assertEqual((new / "draft.md").read_text(), "a new file\n")

    def test_a_mid_phase_rename_keeps_the_commits_and_the_uncommitted_work(self) -> None:
        source = self.rust / "claude-demo-alpha"
        self.write(source / "work.md", "phase work\n")
        _ = self.git("add", "work.md", cwd=source)
        _ = self.git("commit", "-m", "checkpoint: phase 1", cwd=source)
        tip = self.git("rev-parse", "HEAD", cwd=source)
        self.write(source / "work.md", "phase work\nmore, not committed\n")
        self.write(source / "draft.md", "a new file\n")
        plan = (source / "docs/plans/alpha.md").read_bytes()
        self.assert_ok(self.rename())
        destination = self.rust / "claude-demo-gamma"
        self.assertEqual(self.git("branch", "--show-current", cwd=destination), "gamma")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=destination), tip)
        self.assertEqual((destination / "work.md").read_text(), "phase work\nmore, not committed\n")
        self.assertEqual((destination / "draft.md").read_text(), "a new file\n")
        self.assertEqual((destination / "docs/plans/alpha.md").read_bytes(), plan)


    def test_review_refuses_a_branch_that_differs_from_the_pending_move(self) -> None:
        from scripts.production import unit_move

        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        folder = self.rust / "claude-demo-alpha"
        with saved_fixture(self.root) as restore:
            for pending_name in ("", "alpha"):
                with self.subTest(pending_name=pending_name):
                    restore()
                    _ = unit_move.prepare_rename(row, folder, "pending-branch", pending_name or row.name)
                    if not pending_name:
                        path = unit_move.rename_move_path(row.id)
                        fields = unit_move.json_object(unit_move.read_json(path))
                        fields["name"] = ""
                        unit_move.write_json(path, fields)
                    before = file_versions(self.root)
                    result = self.invoke(["rename", "alpha", "alpha", "--to-branch", "cargo-liner-handler"])
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("finish the pending rename to alpha" if pending_name else
                                  "the pending rename record is invalid", result.stderr)
                    self.assertEqual(file_versions(self.root), before)

    def test_to_branch_keeps_the_unit_name_and_folder_and_resumes_its_session(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        folder = self.rust / "claude-demo-alpha"
        tip = self.git("rev-parse", "HEAD", cwd=folder)
        self.write(self.home / f".claude/projects/fixture/{row.current_session}.jsonl", "{}\n")
        session = FolderSessionFixture(row, live=True)
        with session.installed(), RenameDisplays(row).installed():
            self.assert_ok(self.invoke(["rename", "alpha", "alpha", "--to-branch", "cargo-liner-handler"]))
        self.assertEqual(staff.by_id(row.id), row)
        self.assertTrue(folder.is_dir())
        self.assertEqual(self.git("branch", "--show-current", cwd=folder), "cargo-liner-handler")
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=folder), tip)
        self.assertEqual(self.git("--git-dir", str(self.origin), "rev-parse", "cargo-liner-handler"), tip)
        self.assertEqual(session.stops, [])
        self.assertEqual([resumed.id for resumed in session.starts], [])


@final
class FolderRenameTests(FolderRenameFixture):
    old_name: str = "port"
    new_name: str = "x"

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(mock.patch.object(shutdown, "rename_send_notice"))

    def test_rename_finishes_a_pending_folder_move_before_renaming_its_folder_and_branch(self) -> None:
        from dataclasses import replace
        from scripts.production import unit_move

        moved = self.source.with_name("staging-port")
        destination = moved.with_name("staging-x")
        real_git, publish, rename = unit_move.git, staff.set_worktree, staff.rename
        real_relocate = unit_move.relocate_linked_checkout
        with saved_fixture(self.root) as restore:
            for point in ("complete", "folder move", "folder publication", "staff rename", "rename move", "rename branch", "rename publication"):
                with self.subTest(point=point):
                    restore()
                    displays = RenameDisplays(self.owner)
                    displays.pane = displays.tab = self.owner.name

                    interrupted = False

                    def stop_after(step: str) -> None:
                        nonlocal interrupted
                        if step == point and not interrupted:
                            interrupted = True
                            raise SystemExit(91)

                    def git(folder: Path, *arguments: str) -> str:
                        result = real_git(folder, *arguments)
                        if arguments[:2] == ("branch", "-m"):
                            stop_after("rename branch")
                        return result

                    def relocate(checkout: Path, target: Path, identity: worktrees.FolderIdentity) -> Path:
                        result = real_relocate(checkout, target, identity)
                        stop_after("folder move" if checkout == self.source else "rename move")
                        return result

                    def publish_worktree(identity: staff.StaffId,
                                         value: staff.PresentWorktree | staff.RemovedWorktree, *,
                                         expected: staff.PresentWorktree | staff.RemovedWorktree |
                                         staff.WorktreeUnfilled) -> staff.StaffRow:
                        result = publish(identity, value, expected=expected)
                        stop_after("folder publication" if value.path == moved else "rename publication")
                        return result

                    def rename_row(identity: staff.StaffId, name: str) -> staff.StaffRow:
                        result = rename(identity, name)
                        stop_after("staff rename")
                        return result

                    with FolderSessionFixture(self.owner, live=False).installed(), displays.installed():
                        with (mock.patch.object(unit_move, "git", side_effect=git),
                              mock.patch.object(unit_move, "relocate_linked_checkout", side_effect=relocate),
                              mock.patch.object(staff, "set_worktree", side_effect=publish_worktree),
                              mock.patch.object(staff, "rename", side_effect=rename_row)):
                            try:
                                _ = unit_move.move_folder(self.owner.id, moved)
                            except SystemExit as error:
                                self.assertEqual(error.code, 91)
                                _ = unit_move.move_folder(self.owner.id, moved)
                            result = self.command()
                        if point not in ("complete", "folder move", "folder publication"):
                            self.assertEqual(result.returncode, 91, result.stdout + result.stderr)
                            result = self.command()
                        self.assertEqual((result.returncode, result.stderr), (0, ""))
                        self.assertEqual(result.stdout.splitlines()[-1], "done")
                        self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name="x", former_names=(self.owner.name,),
                            worktree=staff.PresentWorktree("natedev", destination)))
                        self.assertEqual(self.git("branch", "--show-current", cwd=destination), "x")
                        self.assertEqual((destination / "kept.txt").read_text(), "Keep this work.\n")
                        self.assertEqual((displays.pane, displays.tab), ("x", "x"))
                        before = file_versions(self.root)
                        commands = list(displays.commands)
                        rerun = self.command()
                        self.assertEqual((rerun.returncode, rerun.stdout, rerun.stderr), (0, "unchanged\n", ""))
                        self.assertEqual(file_versions(self.root), before)
                        self.assertEqual(displays.commands, commands)

    def test_same_name_with_unit_suffix_changes_nothing(self) -> None:
        from scripts.production import unit_move
        from scripts.agents import shutdown

        displays = RenameDisplays(self.owner)
        displays.pane = displays.tab = self.owner.name
        labels = displays.pane, displays.tab, displays.workspace
        before = file_versions(self.root)
        parent = staff.snapshot().parent_of(self.owner)
        assert parent is not None
        arguments = ["rename", f"{parent.name}/port-unit", "port"]
        with (FolderSessionFixture(self.owner, live=False).installed(), displays.installed(),
              mock.patch.object(unit_move, "move_folder", wraps=unit_move.move_folder) as move):
            result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                dict(os.environ), self.checkout)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "unchanged\n", ""))
        move.assert_not_called()
        self.assertEqual(file_versions(self.root), before)
        self.assertEqual(staff.by_id(self.owner.id), self.owner)
        self.assertEqual(self.git("branch", "--show-current", cwd=self.source), "cargo-liner-port")
        self.assertEqual((displays.pane, displays.tab, displays.workspace), labels)
        self.assertEqual(displays.commands, [])

    def test_finished_pending_rename_reports_done_then_unchanged(self) -> None:
        from dataclasses import replace

        renamed = staff.rename(self.owner.id, "x")
        _ = self.git("worktree", "move", str(self.source), str(self.destination))
        _ = self.git("branch", "-m", "cargo-liner-x", cwd=self.destination)
        renamed = staff.set_worktree(renamed.id, staff.PresentWorktree("natedev", self.destination),
                                    expected=renamed.worktree)
        displays = RenameDisplays(renamed)
        displays.pane = displays.tab = renamed.name
        with FolderSessionFixture(renamed, live=False).installed(), displays.installed():
            result = self.command()
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(result.stdout.splitlines()[-1], "unchanged")
            self.assertEqual(staff.by_id(renamed.id), replace(self.owner, name="x", former_names=(self.owner.name,),
                worktree=staff.PresentWorktree("natedev", self.destination)))
            self.assertEqual(self.git("branch", "--show-current", cwd=self.destination), "cargo-liner-x")
            before = file_versions(self.root)
            rerun = self.command()
        self.assertEqual((rerun.returncode, rerun.stdout, rerun.stderr), (0, "unchanged\n", ""))
        self.assertEqual(file_versions(self.root), before)

    def test_displays_change_before_the_folder_and_branch(self) -> None:
        from scripts.production import unit_move

        displays = RenameDisplays(self.owner)
        events: list[str] = []
        real_git = unit_move.git
        real_relocate = unit_move.relocate_linked_checkout

        def display(*arguments: str, **options: object) -> str:
            result = displays.run(*arguments, **options)
            events.append(arguments[0])
            return result

        def git(folder: Path, *arguments: str) -> str:
            if arguments[:2] == ("branch", "-m"):
                events.append("branch")
            return real_git(folder, *arguments)

        def relocate(checkout: Path, destination: Path, identity: worktrees.FolderIdentity) -> Path:
            events.append("folder")
            return real_relocate(checkout, destination, identity)

        with (FolderSessionFixture(self.owner, live=False).installed(), displays.installed(),
              mock.patch.object(pane_reader.HerdrReader, "run", side_effect=display),
              mock.patch.object(unit_move, "git", side_effect=git),
              mock.patch.object(unit_move, "relocate_linked_checkout", side_effect=relocate)):
            result = self.command()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(events, ["pane", "tab", "folder", "branch"])
        self.assertEqual((displays.pane, displays.tab), ("x", "x"))
        self.assertEqual(self.git("branch", "--show-current", cwd=self.destination), "x")
        self.assertEqual((self.destination / "kept.txt").read_text(), "Keep this work.\n")

    def test_same_name_writes_nothing_and_moves_nothing(self) -> None:
        from scripts.production import unit_move
        from scripts.agents import shutdown

        before = file_versions(self.root)
        with (mock.patch.object(shutdown, "rename_repair_displays", return_value=False),
              mock.patch.object(unit_move, "move_folder") as move):
            result = self.command(new="port")
        self.assertEqual(result.returncode, 0, result.stderr)
        move.assert_not_called()
        self.assertEqual(file_versions(self.root), before)
        self.assertEqual(staff.by_id(self.owner.id), self.owner)
        self.assertEqual(self.git("branch", "--show-current", cwd=self.source), "cargo-liner-port")

    def test_new_name_preserves_the_folder_parent_and_sets_the_rule_branch(self) -> None:
        from dataclasses import replace
        from scripts.agents import shutdown

        with (FolderSessionFixture(self.owner, live=False).installed(),
              mock.patch.object(shutdown, "rename_repair_displays", return_value=False)):
            result = self.command()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.source.exists())
        self.assertEqual(self.destination, self.home / "rust/cargo-liner-x")
        self.assertTrue(self.destination.is_dir())
        self.assertEqual(self.git("branch", "--show-current", cwd=self.destination), "x")
        self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name="x", former_names=(self.owner.name,),
            worktree=staff.PresentWorktree("natedev", self.destination)))
        self.assertFalse((self.home / "worktrees/x").exists())

    def test_unmatched_folder_stays_and_reports_one_anomaly_while_branch_moves(self) -> None:
        from dataclasses import replace
        from scripts.agents import shutdown

        original = self.source
        self.source = original.with_name("unmatched")
        _ = self.git("worktree", "move", str(original), str(self.source))
        _ = staff.set_worktree(self.owner.id, staff.PresentWorktree("natedev", self.source),
                              expected=staff.PresentWorktree("natedev", original))
        with (FolderSessionFixture(self.owner, live=False).installed(),
              mock.patch.object(shutdown, "rename_repair_displays", return_value=False)):
            result = self.command()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertTrue(result.stderr.startswith("anomaly:"), result.stderr)
        self.assertTrue(self.source.is_dir())
        self.assertFalse(self.destination.exists())
        self.assertEqual(self.git("branch", "--show-current", cwd=self.source), "x")
        self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name="x", former_names=(self.owner.name,)))


@final
class StartupRenameTests(FolderRenameFixture):
    old_name: str = "startup"

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(mock.patch.object(shutdown, "rename_send_notice"))
        _ = self.enterContext(mock.patch.object(shutdown, "rename_repair_displays", return_value=False))
        _ = fixture_unit_saved_name(self.owner, "startup-unit")

    @property
    def restart_info(self) -> str:
        return f"info: startup: was already stopped; agents restart --only {self.owner.id}\n"

    def restore_startup_name(self) -> subprocess.CompletedProcess[str]:
        arguments = ["rename", str(self.owner.id), "startup"]
        return invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments, dict(os.environ), self.checkout)

    def test_restore_startup_name_keeps_the_matching_folder_and_sets_the_rule_branch(self) -> None:
        result = self.restore_startup_name()

        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, self.restart_info + "done\n", ""))
        self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, former_names=("startup-unit",)))
        self.assertTrue(self.source.is_dir())
        self.assertEqual(self.git("branch", "--show-current", cwd=self.source), "startup")
        self.assertIsNone(unit_move.pending_rename(self.owner.id))

    def test_restore_startup_name_reports_only_the_unmatched_folder(self) -> None:
        folder = self.source.with_name("unmatched")
        _ = self.git("worktree", "move", str(self.source), str(folder))
        location = staff.PresentWorktree(remote.local_machine(), folder)
        _ = staff.set_worktree(self.owner.id, location, expected=self.owner.worktree)

        result = self.restore_startup_name()

        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (0, self.restart_info + "done\n", f"anomaly: folder {folder} does not end with -startup-unit\n"))
        self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, worktree=location, former_names=("startup-unit",)))
        self.assertTrue(folder.is_dir())
        self.assertEqual(self.git("branch", "--show-current", cwd=folder), "startup")
        self.assertIsNone(unit_move.pending_rename(self.owner.id))


class UnitRenameSessionsTests(UnitRenameFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        bind_private_run_roots(self, self.root)
        _ = self.enterContext(mock.patch.object(shutdown, "rename_send_notice"))

    def test_recordless_rename_keeps_the_staff_session_without_a_launch(self) -> None:
        row = next(row for row in staff.find(kind="unit") if row.name == "alpha")
        panes: list[pane_reader.PaneIdentity] = [
            {"pane_id": "w1:p1", "workspace_id": "w1", "terminal_id": "t1",
             "label": "alpha", "session_id": row.current_session},
            {"pane_id": "w1:p2", "workspace_id": "w1", "terminal_id": "t2",
             "label": "other", "session_id": "unrelated-session"},
        ]
        def native_process(pane: str, kind: str, timeout: float, *,
                           pane_row: Mapping[str, object] | pane_reader.PaneNotRead = pane_reader.PANE_NOT_READ) -> pane_reader.NativeAgentProcess:
            del timeout, pane_row
            session = row.current_session if pane == "w1:p1" else "unrelated-session"
            identity = pane_reader.PaneSessionReport(session) if kind == "codex" else pane_reader.EnvironmentThread(session)
            return pane_reader.NativeAgentProcess(identity, "fixture-generation", {})

        with (mock.patch.object(pane_reader.HerdrReader, "panes", return_value=panes),
              mock.patch.object(herdr.Herdr, "native_pane_process", side_effect=native_process),
              mock.patch.object(herdr.Herdr, "retitle", return_value=True) as displays,
              mock.patch.object(herdr.Herdr, "start_agent") as launches):
            self.assert_ok(self.rename())
        displays.assert_called_once_with("w1:p1", "gamma")
        launches.assert_not_called()
        self.assertEqual(staff.by_id(row.id), replace(
            row, name="gamma", former_names=(row.name,),
            worktree=staff.PresentWorktree("natedev", self.rust / "claude-demo-gamma")))

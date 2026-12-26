"""Move a private unit worktree with native session evidence and row lifecycle calls."""
from __future__ import annotations

from scripts.production import list_records
from scripts.berth import work_name
from scripts.herdr import foreground_test_support
from scripts.agents import member_launch, remote
from scripts.herdr import pane_launch, herdr_types

import io
import json
import math
import os
import shutil
import subprocess
import sys
import time
import unittest
from collections.abc import Callable, Generator, Iterable
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Literal, Never, cast, final, override
from unittest import mock
from uuid import uuid4

from scripts.accounts import accounts
from scripts.message import review_hold, send, sessions
from scripts.message import codex_daemon
from scripts.message.codex_test_support import write_codex_account
from scripts.production import fake_unit_host, production_admission, production_doc, session_staff, staff, the_list, unit_move, unit_queue
from scripts.production.add_unit_test_support import AddUnitTestCase
from scripts.production.cli_fixture import invoke_cli
from scripts.production.rename_unit_test_support import FolderRenameFixture, FolderSessionFixture
from scripts.production.rename_rerun_test_support import file_versions, saved_fixture
# RenameDisplays keeps the real Herdr.panes. Import it before setUpModule patches that method.
from scripts.production.rename_test_support import RenameDisplays
from scripts.production.staff_test_support import (
    use_direct_git_locks, create_staff_launch_claude_account, fixture_member, fixture_runtime_id, fixture_unit_saved_name, fixture_worker,
)
from scripts.whoami import note_file
from scripts.agents import pane_record, restart, shutdown_record
from scripts.lib import build_folders, git_files, limit_stops
from scripts.lint.memory_test_support import write_config_fixture, write_main_checkout_fixture
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.test_models_registry import use_default_code_mode
from scripts.herdr import pane_reader, herdr
from scripts.herdr.test_worker_panes import PaneWorld
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.fixture_test_support import set_up_fixture
from scripts.worktree import worktree_links, worktrees


def setUpModule() -> None:
    use_direct_git_locks()
    # Session fixtures have no panes unless a test supplies pane evidence.
    _ = unittest.enterModuleContext(mock.patch.object(pane_reader.HerdrReader, "panes", return_value=[]))


def stop_before_git_repair(unit: staff.StaffId, source: Path, destination: Path, *, relative: bool) -> None:
    """Leave the files as a hard stop does between the rename and the Git repair."""
    entry = git_files.at(source).git_dir
    if relative:
        _ = (source / ".git").write_text(f"gitdir: {os.path.relpath(entry, source)}\n")
    _ = (entry / "locked").write_text(f"staff:{unit}\n")
    destination.parent.mkdir(parents=True, exist_ok=True)
    _ = source.rename(destination)


class BoundDirectorLifecycleTests(unittest.TestCase):
    def test_parent_operations_keep_the_switched_directors_open_phases(self) -> None:
        for family in ("claude", "codex"):
            with self.subTest(family=family), ExitStack() as scope:
                self.check_parent_operations(family, scope)

    def check_parent_operations(self, family: Literal["claude", "codex"], scope: ExitStack) -> None:
        from scripts.agents import shutdown, stop_resume
        from scripts.direct import phase_reservation
        from scripts.lib import conf_fixture, models_registry
        from scripts.production import add_showrunner, add_unit, demote_showrunner, promote_showrunner
        from scripts.production import production_lifecycle, showrunners, transfer_unit, unit_effort, unit_lookup, worker
        from scripts.production.production_doc import read_production
        from scripts.production.test_demote_showrunner import DemoteShowrunnerTests

        prefix = f"i1716-{uuid4().hex}-3"
        case = DemoteShowrunnerTests()
        case.parent_name = f"{prefix}-parent"
        case.child_name = f"{prefix}-director"
        _ = set_up_fixture(scope.callback, case)
        host = remote.local_machine()
        name = case.child_name
        child = case.child
        location = staff.PresentWorktree(host, case.child_tree)
        source = staff.change_director(child.id, staff.UnitRole(name, case.parent.id, location, "direct"))
        profile = "codex:sol:high" if family == "codex" else "claude:opus:high"
        other_profile = "claude:sonnet:medium"
        other = fixture_member("test_showrunner", name=f"{prefix}-other")
        namesake = fixture_member("test_unit", name=name, parent=other.id)
        model_path = case.root / "models.conf"
        text = conf_fixture.TEST_CONFIG_DEFAULTS["models.conf"]
        write_text_atomic(model_path, text + conf_fixture.APPROVED_MODEL_PROFILES
                          + f"unit.{case.parent.name}/{name}={profile}\nunit.{other.name}/{name}={other_profile}\n")
        models_cache = case.root / "models_cache.json"
        write_text_atomic(models_cache, json.dumps({"models": [{"slug": "gpt-6.2-sol", "visibility": "list",
                                                               "supported_reasoning_levels": [{"effort": "high"}]}]}))
        with mock.patch.dict(os.environ, {"MODELS_CONFIG_FILE": str(model_path),
                                          "CODEX_MODELS_CACHE_FILE": str(models_cache)}):
            owner, artifacts = self.bind_phase_run(source, family)
            self.assertEqual(phase_reservation.retained_phase_home(owner), case.child_tree)

            def assert_state(role: str, key: str) -> staff.StaffRow:
                record = staff.snapshot()
                current = record.by_id(owner.id)
                assert current is not None
                self.assertEqual((current.kind, current.current_session, current.ownership, current.run),
                                 (f"test_{role}", owner.current_session, owner.ownership, owner.run))
                assert isinstance(current.run, staff.OpenRun)
                for phase in ("1", "2"):
                    directory = phase_reservation.phase_directory(current.run.path, phase)
                    self.assertEqual(phase_reservation.phase_worktree(directory).root, case.child_tree)
                    self.assertEqual(phase_reservation.phase_session_for_owner(current, current.run.path, phase),
                                     work_name.legacy_work_name(source.current_session, phase))
                configuration = models_registry.launch_snapshot()
                for kind, identity, expected in ((role, current.id, (key, profile)),
                                                 ("unit", namesake.id, (f"unit.{other.name}/{name}.model", other_profile))):
                    selected = models_registry.resolve_profile_owner(kind, identity, record)
                    chosen = models_registry.resolve_owned_profile(selected, configuration)
                    self.assertEqual((chosen.key, chosen.triple.value()), expected)
                self.assertEqual(staff.by_id(case.worker.id), case.worker)
                self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in artifacts}, artifacts)
                return current

            claude = case.claude._replace(session_id=owner.current_session)
            pane = replace(case.marked, claude=claude, identity=unit_lookup.LiveSession(owner.current_session))
            if family == "codex":
                pane = replace(pane, claude=unit_lookup.ClaudeNotRunning(),
                    process=session_staff.ProvedCodexPaneProcess(4242, "codex"),
                    generation=session_staff.ProvedProcessGeneration(4242, "fixture-start"))
            _ = scope.enter_context(mock.patch.object(herdr.Herdr, "prompt_input_state",
                                                      return_value=herdr.PromptInputReady(idle=True)))

            def stop_promotion(promotion: promote_showrunner.Promotion) -> bool:
                if family == "claude":
                    path = promote_showrunner.promotion_record(promotion.parent, promotion.unit)
                    journal = cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))
                    self.assertEqual(list(journal), ["unit", "child_doc", "target", "showrunner_log", "session_id",
                        "session", "pane", "socket", "pid", "worktree", "unit_type", "launched_at"])
                return True

            timers = case.root / "notifier"
            timer = timers / f"showrunner-{case.parent.id}" / "conf"
            timer.parent.mkdir(parents=True)
            write_text_atomic(timer, f"TARGET=session:{case.parent.id}\n")
            with (mock.patch.object(unit_lookup, "labeled_session", return_value=pane),
                  mock.patch.object(showrunners, "NOTIFIER_STATE_DIR", timers),
                  mock.patch.object(production_lifecycle, "require_new_document"),
                  mock.patch.object(add_showrunner, "checked"),
                  mock.patch.object(promote_showrunner, "stop", side_effect=stop_promotion),
                  mock.patch.object(promote_showrunner, "showrunner_account_directory", return_value=case.root / "showrunner-account"),
                  mock.patch.object(add_showrunner, "main", return_value=0) as promote_launch,
                  mock.patch.object(worker, "restore", return_value=worker.ExitCode.OK),
                  redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(promote_showrunner.main([f"{case.parent.name}/{name}", "--doc", str(case.child_doc), "--log", "child.log"]), 0, errors.getvalue())
            promotion_args = cast(list[str], promote_launch.call_args.args[0])
            self.assertIn(owner.current_session, promotion_args)
            if family == "codex":
                self.assertEqual(promotion_args[promotion_args.index("--account") + 1], "codex1")
                self.assertNotIn("--config-dir", promotion_args)
            promoted = assert_state("showrunner", f"showrunner.{name}.model")
            self.assertEqual(phase_reservation.retained_phase_home(promoted), case.child_tree)
            assert isinstance(owner.home, staff.SessionHome)
            selected = (accounts.CodexWorkersAccount("codex1", owner.home.path) if family == "codex"
                        else accounts.NamedAccount("claude2", owner.home.path))
            receipt = herdr.PromptSubmitted(datetime.now(UTC))
            place = herdr.HerdrPlace("fixture", "w1:p2")
            submitted = herdr.AgentLaunched(place.pane, receipt)
            terminal = "director-terminal"
            generation = herdr.AgentProcessIdentity(4242, 123)
            native = pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(owner.current_session), "fixture-start", {})
            entry = pane_launch.launch(place.pane, owner.current_session, str(case.child_tree),
                                       {"CODEX_HOME": str(owner.home.path)}, ["codex"], kind="codex")
            entry.update(pid=generation.pid, proc_start=native.started)
            director_pane = add_unit.VerifiedCodexLaunch(
                place, herdr.SessionTranscript(owner.home.path, owner.current_session), entry, ["codex"])
            pane_row = pane_reader.PaneIdentity(pane_id=place.pane, terminal_id=terminal, workspace_id="w1",
                                          label=name, session_id=owner.current_session)
            configuration = models_registry.launch_snapshot()
            resolved_profile = models_registry.resolve_owned_profile(
                models_registry.resolve_profile_owner("showrunner", promoted.id, staff.snapshot()), configuration)
            with (mock.patch.object(herdr, "start_server"),
                  mock.patch.object(herdr, "shared_session", return_value="fixture"),
                  mock.patch.object(herdr, "launch_agent", return_value=submitted) as launch,
                  mock.patch.object(pane_reader.HerdrReader, "panes", return_value=[pane_row]),
                  mock.patch.object(herdr.Herdr, "pane_agent_process", return_value=generation) as process,
                  mock.patch.object(pane_reader, "native_process", return_value=native),
                  mock.patch.object(add_unit, "verify_codex_director", return_value=director_pane),
                  mock.patch.object(add_unit, "submit_codex_director", return_value=receipt) as submit):
                _ = add_showrunner.launch(read_production(promoted), "", "", promoted.current_session,
                                          case.child_tree, selected, retained_owner=promoted,
                                          before_prompt=lambda transcript: self.assertEqual(transcript, director_pane.transcript),
                                          configuration=configuration, profile=resolved_profile)
            if family == "codex":
                process.assert_called_once_with(place.pane, terminal)
                self.assertEqual(submit.call_args.kwargs["claimed_recipient"], herdr.ClaimedPromptRecipient(
                    terminal, herdr.PromptRecipientProcess(generation.pid, native.started), generation))
            self.assertEqual(launch.call_args.kwargs["kind"], family)
            environment = cast(dict[str, str], launch.call_args.args[4])
            self.assertEqual(environment[phase_reservation.SESSION_ENVIRONMENT], source.current_session)
            case.stop.side_effect = None
            case.stop.return_value = True
            case.start.side_effect = None
            case.start.return_value = 2
            live = unit_lookup.ProvedLiveUnit(pane)
            with mock.patch.object(demote_showrunner, "live_session", side_effect=[live, unit_lookup.ProvedAbsentUnit()]):
                status, _, errors = case.run_command()
            self.assertEqual(status, 1, errors)
            self.assertIn("unit restart failed", errors)
            demotion_args = cast(list[str], case.start.call_args.args[0])
            self.assertIn(owner.current_session, demotion_args)
            if family == "codex":
                self.assertEqual(demotion_args[demotion_args.index("--account") + 1], "codex1")
                self.assertNotIn("--config-dir", demotion_args)
            demoted = assert_state("unit", f"unit.{case.parent.name}/{name}.model")
            self.assertEqual(demoted.parent, staff.ReportsTo(case.parent.id))
            with mock.patch.object(demote_showrunner, "live_session", return_value=unit_lookup.ProvedAbsentUnit()):
                status, _, errors = case.run_command()
            self.assertEqual(status, 1, errors)
            self.assertIn("unit restart failed", errors)
            case.stop.assert_called_once()
            proof = [herdr_types.HerdrFailure("fixture identity pending"), source.current_session, owner.current_session]
            with (mock.patch.object(stop_resume, "stop", return_value=stop_resume.NotRunning(owner.current_session)) as stop,
                  mock.patch.object(herdr, "shared_session", return_value="fixture"),
                  mock.patch.object(herdr, "launch_agent", return_value=herdr.AgentLaunched(
                      "w1:p2", herdr.PromptSubmissionNotRequired())) as launch,
                  mock.patch.object(pane_reader.HerdrReader, "pane_row", return_value={"pane_id": "w1:p2"}),
                  mock.patch.object(herdr.Herdr, "native_session", side_effect=proof),
                  redirect_stderr(io.StringIO()) as restore_errors):
                if family == "codex":
                    self.assertEqual(demote_showrunner.restore(case.journal()), 1)
                    pending = case.journal().read_bytes()
                    self.assertIn("fixture identity pending", restore_errors.getvalue())
                    self.assertEqual(demote_showrunner.restore(case.journal()), 1)
                    self.assertEqual(case.journal().read_bytes(), pending)
                    self.assertIn("the pane has another session", restore_errors.getvalue())
                self.assertEqual(demote_showrunner.restore(case.journal()), 0)
            stop.assert_called_once()
            launch.assert_called_once()
            self.assertFalse(case.journal().exists())
            self.assertEqual(launch.call_args.args[5], family)
            self.assertIn(owner.current_session, cast(list[str], launch.call_args.args[6]))
            environment = cast(dict[str, str], launch.call_args.args[4])
            self.assertEqual(environment[phase_reservation.SESSION_ENVIRONMENT], source.current_session)
            self.assertNotIn("CLAUDE_CODE_SESSION_ID", environment)
            self.assertNotIn("CODEX_THREAD_ID", environment)
            if family == "codex":
                self.assertEqual(environment["CODEX_HOME"], str(owner.home.path))
            restored = assert_state("showrunner", f"showrunner.{name}.model")
            self.assertEqual(restored.parent, staff.ReportsTo(case.parent.id))

            case.start.return_value = 0
            with mock.patch.object(demote_showrunner, "live_session", side_effect=[live, unit_lookup.ProvedAbsentUnit()]):
                status, _, errors = case.run_command()
            self.assertEqual(status, 0, errors)
            receiving = fixture_member("test_showrunner", name=f"{prefix}-receiving",
                                       doc=staff.LiveDoc(host, case.checkout / "receiving.md"))
            assert isinstance(receiving.doc, staff.LiveDoc)
            write_text_atomic(receiving.doc.path, case.document())
            production = read_production(receiving)
            with (mock.patch.object(transfer_unit, "place_unit"),
                  mock.patch.object(showrunners, "send_to_address", return_value=showrunners.NoticeDelivery()) as send_notice,
                  redirect_stdout(io.StringIO())):
                _ = transfer_unit.apply(case.parent.name, name, production.name)
                _ = transfer_unit.apply(case.parent.name, name, production.name)
            send_notice.assert_called_once()
            transferred = assert_state("unit", f"unit.{production.name}/{name}.model")
            self.assertEqual(transferred.parent, staff.ReportsTo(receiving.id))
            if isinstance(selected, accounts.NamedAccount):
                request = add_unit.UnitLaunch(production=production, branch=case.child_branch, worktree=case.child_tree,
                    plan=add_unit.PlanGiven(case.plan_relative), port=add_unit.OmittedCell(),
                    session=add_unit.ResumedSession(transferred.current_session, case.child_tree), timeout=1,
                    identity=add_unit.UnitIdentity(name, name))
                with (mock.patch.object(herdr, "start_server"),
                      mock.patch.object(herdr, "shared_session", return_value="fixture"),
                      mock.patch.object(herdr, "launch_agent", return_value=submitted) as launch):
                    _ = add_unit.launch_session(request, add_unit.DirectorAgent("opus", add_unit.Effort("high")),
                                                "Resume fixture work.", selected, retained_owner=transferred)
                environment = cast(dict[str, str], launch.call_args.args[4])
                self.assertEqual(environment[phase_reservation.SESSION_ENVIRONMENT], source.current_session)
            current_owner = staff.resolve_owner(staff.snapshot(), transferred.id)
            stale = replace(pane, claude=claude._replace(session_id=source.current_session),
                            identity=unit_lookup.LiveSession(source.current_session))
            staff_owners = {production.name: {name: current_owner}}
            with (mock.patch.object(unit_effort, "read_place", return_value="fixture pane"),
                  mock.patch.object(unit_effort, "type_place") as type_command):
                unproved = unit_lookup.LabeledProductions({production.name: {name: stale}}, staff_owners=staff_owners)
                self.assertIn("differs from the staff owner", unit_effort.director_lines(unproved, "medium", False)[0])
                type_command.assert_not_called()
                proved = replace(unproved, units={production.name: {name: pane}})
                if family == "codex":
                    self.assertEqual(unit_effort.director_lines(proved, "medium", False),
                                     [f"{name}: skipped — Codex owns the pane"])
                    type_command.assert_not_called()
                else:
                    self.assertEqual(unit_effort.director_lines(proved, "medium", False), [f"{claude.name}: sent"])
                    type_command.assert_called_once_with(pane.place, "/effort medium", target=owner.current_session)
            with (mock.patch.object(stop_resume, "stop_unit_workers", return_value=[]),
                  mock.patch.object(shutdown, "_message"), redirect_stdout(io.StringIO())):
                self.assertEqual(shutdown.main(["pause", transferred.id, "--why", "Fixture hold"]), 0)
            self.assertIsInstance(assert_state("unit", f"unit.{production.name}/{name}.model").paused, staff.Paused)
            renamed = f"{prefix}-renamed"
            with (mock.patch.object(shutdown, "rename_send_notice"),
                  mock.patch.object(shutdown, "rename_repair_displays", return_value=False),
                  redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO())):
                self.assertEqual(shutdown.main(["rename", transferred.id, renamed]), 0, errors.getvalue())
            renamed_row = assert_state("unit", f"unit.{production.name}/{renamed}.model")
            self.assertEqual((renamed_row.name, renamed_row.parent), (renamed, staff.ReportsTo(receiving.id)))
            self.check_reboot_restart(case.root, renamed_row, family, source.current_session)
            _ = assert_state("unit", f"unit.{production.name}/{renamed}.model")

    def check_reboot_restart(self, root: Path, owner: staff.StaffRow, family: Literal["claude", "codex"],
                             berth_key: str) -> None:
        from scripts.agents import reboot
        from scripts.direct import phase_reservation

        state = root / "shutdown"
        checkpoint = state / "reboot.json"
        terminal = io.StringIO()
        output = io.StringIO()
        log = reboot.RunLog(output, UTC)
        assert isinstance(owner.home, staff.SessionHome)
        assert isinstance(owner.worktree, staff.PresentWorktree)
        assert isinstance(owner.parent, staff.ReportsTo)
        checkout = owner.worktree.path
        arguments = ["resume" if family == "codex" else "--resume", owner.current_session]
        configured = member_launch.ConfiguredLaunch(note_file.NumberedAccountLabel(family, 1),
            member_launch.ModelId("gpt-test" if family == "codex" else "opus"),
            member_launch.Effort("high"), owner.home.path)

        def prepare(identity: str, folder: str, environment: dict[str, str],
                    unset: frozenset[str]) -> herdr.PreparedAgentEnvironment:
            self.assertEqual(identity, owner.current_session)
            self.assertEqual(Path(folder), checkout)
            self.assertEqual(staff.by_id(owner.id), owner)
            return herdr.PreparedAgentEnvironment(Path(folder), environment, unset)

        observations = restart.RestartObservations(herdr.CodexConversations({}, ()), {}, frozenset(), {})
        with (mock.patch.dict(os.environ, {"SHUTDOWN_STATE_DIR": str(state)}),
              mock.patch.object(herdr, "shared_session", return_value="fixture"),
              mock.patch.object(herdr, "restore_server", return_value=herdr.ServerAdopted()),
              mock.patch.object(herdr.Herdr, "sort_tabs", return_value=herdr.WorkspacesKeptForSplitTabs([])),
              mock.patch.object(restart, "_observations", return_value=observations),
              mock.patch.object(restart, "session_launch", return_value=(family, {}, arguments)),
              mock.patch.object(member_launch, "configured_launch", return_value=configured),
              mock.patch.object(accounts, "check_claude_launch_credit"),
              mock.patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              mock.patch.object(herdr, "prepare_session_environment", side_effect=prepare),
              mock.patch.object(herdr.Herdr, "saved_row_tab", return_value=herdr.NewTab("fixture", owner.name)),
              mock.patch.object(herdr.Herdr, "remember_row_tab") as remember,
              mock.patch.object(herdr.Herdr, "prompt") as prompt,
              mock.patch.object(herdr, "launch_prepared_agent", return_value=herdr.AgentLaunched(
                  "w1:p2", herdr.PromptSubmissionNotRequired())) as launch,
              mock.patch.object(os, "kill", side_effect=AssertionError("No live process may receive a signal"))):
            shutdown_record.save([owner.id])
            reboot.Checkpoint(reboot.Step.START).save(checkpoint)
            self.assertEqual(reboot.run_steps(checkpoint, state / "reboot.log", terminal, log, 0.01), (False, []),
                             output.getvalue())
            self.assertEqual(shutdown_record.read(), [])
        launch.assert_called_once()
        remember.assert_called_once_with(str(owner.id), "w1:p2")
        prepared = cast(herdr.PreparedAgentEnvironment, launch.call_args.args[2])
        self.assertEqual(prepared.env[phase_reservation.SESSION_ENVIRONMENT], berth_key)
        self.assertEqual(launch.call_args.args[3], family)
        launched = cast(list[str], launch.call_args.args[4])
        self.assertEqual(launched[launched.index(arguments[0]) + 1], owner.current_session)
        if family == "codex":
            prompt.assert_called_once()
            self.assertEqual(prompt.call_args.kwargs["target"], owner.current_session)
        else:
            self.assertIsInstance(cast(object, launch.call_args.args[5]), herdr.OpeningPrompt)
            prompt.assert_not_called()

    def bind_phase_run(self, source: staff.StaffRow, family: Literal["claude", "codex"]
                       ) -> tuple[staff.StaffRow, dict[Path, tuple[bytes, int]]]:
        from scripts.direct import phase_reservation
        from scripts.lib import berth_board, unit_runs

        assert isinstance(source.worktree, staff.PresentWorktree)
        checkout = source.worktree.path
        run = checkout.parent / "retained-run"
        run.mkdir()
        row = staff.set_run(source.id, staff.OpenRun(run))
        stamp = datetime.now(UTC)
        source_family = "claude" if family == "codex" else "codex"
        row = staff.publish_owner(row, row.current_session, source_family, source.worktree.machine, started_at=stamp)
        head = phase_reservation.commit_id(checkout, "HEAD")
        progress = run / unit_runs.STATE_FILE
        phases = ("1", "2")
        write_text_atomic(progress, json.dumps({"owner_staff_id": row.id, "open_phases": [
            {"id": phase, "instance_id": f"fixture-{phase}", "status": "active"} for phase in phases]}))
        saved_files = [progress]
        identities: dict[str, dict[str, str]] = {}
        for phase in phases:
            directory = phase_reservation.phase_directory(run, phase)
            _ = phase_reservation.enroll(directory, phase, "board_ready")
            state = directory / phase_reservation.STATE_FILE
            baseline = directory / phase_reservation.BASELINE_FILE
            identity = {"reservation_id": f"reservation-{phase}", "coordination_run_id": f"coordination-{phase}"}
            key = work_name.legacy_work_name(row.current_session, phase)
            identities[key] = identity
            name_file = directory / work_name.WORK_NAME_FILE
            write_text_atomic(name_file, key)
            write_text_atomic(state, json.dumps({"kind": "active", "active_phase_reservation": {
                **identity, "phase": phase, "phase_start_head": head}}))
            write_text_atomic(baseline, head + "\n")
            saved_files.extend((state, baseline, name_file))
        common = subprocess.run(["git", "-C", str(checkout), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                capture_output=True, text=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        session_map = Path(common.stdout.strip()) / phase_reservation.LEDGER_DIRECTORY / phase_reservation.SESSION_MAP_FILE
        session_map.parent.mkdir()
        write_text_atomic(session_map, json.dumps({"identities": identities}))
        detached = run / "detached_runs" / "fixture.log"
        detached.parent.mkdir()
        write_text_atomic(detached, "The fixture work stays with its run.\n")
        saved_files.extend((session_map, detached))
        holders = berth_board.Board(tuple(berth_board.Reservation(
            f"reservation-{phase}", "fixture", checkout, "fixture", (), "active", "blocking") for phase in phases))
        with (mock.patch.object(berth_board, "read_board", return_value=holders),
              mock.patch.object(phase_reservation, "_lifecycle", return_value={"status": "active"})):
            handoff = phase_reservation.capture_phase_handoff(row)
            assert handoff is not None
            fenced = staff.fence_switch_owner(row)
            destination = staff.native_id(fixture_runtime_id(row.name + "-successor"))
            phase_reservation.bind_phase_handoff(fenced, destination, uuid4().hex, handoff)
            owner = staff.publish_switch_owner(
                fenced, destination, staff.NativeOwnerStart(family, source.worktree.machine, stamp),
                home=staff.SessionHome(Path.home() / ".codex1" if family == "codex" else checkout.parent / "claude-home"))
        assert isinstance(owner.home, staff.SessionHome)
        from scripts.production.staff_test_support import fixture_session

        if family == "codex":
            write_codex_account(owner.home.path, note_file.notes_dir(), "codex1")
            fixture_session(destination, staff.CodexBackend(owner.home.path))
        else:
            transcript = owner.home.path / "projects" / "fixture" / f"{destination}.jsonl"
            transcript.parent.mkdir(parents=True)
            write_text_atomic(transcript, json.dumps({"type": "user", "message": {"content": "Resume the fixture work."}}) + "\n")
        return owner, {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in saved_files}


class AddUnitResumeFolderTests(AddUnitTestCase):
    @override
    def setUp(self) -> None:
        super().setUp()
        write_main_checkout_fixture(Path(self.env["CONF_DIR"]), "origin", self.checkout)

    def test_resuming_a_stopped_unit_tab_retires_the_old_record_before_a_folder_move(self) -> None:
        from scripts.production import add_unit
        from scripts.production import unit_lookup
        from scripts.agents.test_pane_record_recovery import FakeClient
        from datetime import datetime, timezone

        old = self.root / "project-alpha"
        owner = self.prepare_restored_worktree("alpha", old)
        records = self.root / "move-launches"
        self.env["HERDR_PANE_RECORD_DIR"] = str(records)
        config = Path(self.env["HOME"]) / ".claude2"
        original = pane_record.launch("w7:p1", owner.current_session, str(old),
            {"CLAUDE_CONFIG_DIR": str(config)}, ["claude", "-n", "alpha", "--model", "opus"])
        client = FakeClient([{"pane_id": "w7:p1", "tab_id": "w7:t1", "workspace_id": "w7", "label": "alpha"}])
        shell_pid = 998041
        def close(*arguments: str) -> subprocess.CompletedProcess[str]:
            self.assertEqual(arguments, ("pane", "close", "w7:p1"))
            FakeClient.close_tab_of(client, arguments[2])
            return subprocess.CompletedProcess(arguments, 0, "", "")

        labeled = unit_lookup.LabeledSession("alpha", unit_lookup.ClaudeNotRunning(),
            herdr.HerdrPlace("agents", "w7:p1"), identity=unit_lookup.LiveSession(owner.current_session))

        def launch(request: add_unit.UnitLaunch, _director: add_unit.DirectorAgent, _prompt: str,
                   _account: accounts.ClaudeLaunchAccount, *, target: str = "", model: str = "",
                   autocompact_window: str = "") -> herdr.PromptSubmitted:
            _ = (target, model, autocompact_window)
            replacement = pane_record.launch("w7:p3", owner.current_session, str(request.worktree),
                {"CLAUDE_CONFIG_DIR": str(config)}, ["claude", "--resume", owner.current_session])
            pane_record.write("agents", replacement)
            return herdr.PromptSubmitted(datetime.now(timezone.utc))

        with (mock.patch.object(pane_record, "RECORD_DIR", records),
              mock.patch("scripts.agents.pane_record.RECORD_DIR", records),
              mock.patch.dict(os.environ, self.env)):
            write_text_atomic(config / "projects/fixture" / f"{owner.current_session}.jsonl", "")
            pane_record.write("agents", original)
            with (mock.patch.object(add_unit, "launched_unit", return_value=add_unit.LabeledSessionFound(labeled)),
                  mock.patch.object(add_unit, "launch_session", side_effect=launch),
                  mock.patch.object(add_unit, "wait_for_remote_control", return_value=labeled),
                  client.empty_shell(shell_pid, old),
                  mock.patch.object(client, "run", side_effect=close),
                  mock.patch.object(herdr, "Herdr", return_value=client)):
                resumed = self.cli("alpha", "docs/plans/given.md", "--resume", owner.current_session,
                                   "--cwd", str(old), "--model", "opus")
            shutil.rmtree(Path(self.env["HERDR_PROC"]) / str(shell_pid))
            shutil.rmtree(Path(self.env["HERDR_PROC"]) / "102")
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            destination = self.root / "moved-alpha"
            arguments = ["move-folder", "--unit", owner.id, "--to", str(destination)]
            with (mock.patch.object(pane_reader.HerdrReader, "panes", return_value=[]),
                  mock.patch.object(herdr, "herdr_processes", return_value=[]),
                  mock.patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive())):
                moved = invoke_cli(unit_move, lambda: unit_move.main(arguments), arguments, self.env, self.checkout)
            self.assertEqual(moved.returncode, 0, moved.stderr)
            publications = [entry for entry in pane_record.read("agents").values()
                            if pane_launch.reference_id(entry) in (owner.id, owner.current_session)]
            self.assertEqual([(entry["pane_id"], pane_record.resume_launch(entry)["cwd"]) for entry in publications],
                             [("w7:p3", str(destination))])


class UnitFolderMoveTests(FolderRenameFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        create_staff_launch_claude_account("claude2", "claude2@example.invalid")
        write_codex_account(self.home / ".codex1", note_file.notes_dir(), "codex1")

    def test_lost_reply_keeps_output_after_restart_with_stale_local_staff(self) -> None:
        from scripts.lib import finished_output

        root = build_folders.build_root().resolve()
        destination = root / "project" / self.owner.name / "new-home"
        destination.mkdir(parents=True)
        moved = staff.PresentWorktree(remote.local_machine(), destination)
        old = self.owner.worktree
        local_replica = staff.local_snapshot()
        store = cast(Callable[..., None], getattr(staff, "_store"))

        def stop_after_commit(*args: object, **kwargs: object) -> None:
            store(*args, **kwargs)
            raise staff.StaffUnreadable("staff owner reply was lost")

        with mock.patch.object(staff, "_store", side_effect=stop_after_commit):
            with self.assertRaisesRegex(staff.StaffUnreadable, "reply was lost"):
                _ = staff.set_worktree(self.owner.id, moved, expected=old)
        name = build_folders.PublicationName(root, destination)
        with (mock.patch.object(staff, "local_snapshot", return_value=local_replica),
              build_folders.hold_publication_names((name,))):
            self.assertIn("remains unresolved", finished_output.staff_home_output_use(destination, root))
        check = """
from pathlib import Path
import sys
from scripts.lib import finished_output
path, root = map(Path, sys.argv[1:])
print(finished_output.staff_home_output_use(path, root))
"""
        restarted = subprocess.run([sys.executable, "-c", check, str(destination), str(root)],
                                   cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=15)
        self.assertEqual(restarted.returncode, 0, restarted.stderr)
        self.assertIn("remains unresolved", restarted.stdout)
        self.assertEqual(staff.set_worktree(self.owner.id, moved, expected=old).worktree, moved)
        self.assertEqual(build_folders.publication_removal_use((name,)), "")
        self.assertEqual(finished_output.staff_home_output_use(destination, root), finished_output.STAFF_HOME_OUTPUT)

    def test_moves_recheck_the_source_after_the_row_lock(self) -> None:
        root = build_folders.build_root()
        original = staff.snapshot()
        replaced = replace(self.owner, worktree=staff.PresentWorktree(
            remote.local_machine(), root / "project" / self.owner.name / "other"))
        stale = replace(self.owner, worktree=staff.PresentWorktree(
            remote.local_machine(), root / "project" / self.owner.name / "old"))
        snapshots = tuple(replace(original, rows=tuple(row if row.id != self.owner.id else member
                                  for row in original.rows)) for member in (stale, replaced))
        for move in (unit_move.move_idle_folder, unit_move.move_folder):
            with self.subTest(move=move.__name__):
                with (mock.patch.object(staff, "snapshot", side_effect=(snapshots[0], *snapshots)),
                      self.assertRaisesRegex(unit_move.RenameRefused, "changed during move lock acquisition")):
                    _ = move(self.owner.id, self.destination, branch=unit_move.KeepBranch.CURRENT)
                self.assertEqual(staff.by_id(self.owner.id), self.owner)
                self.assertTrue(self.source.is_dir())
                self.assertFalse(self.destination.exists())

    def replace_source(self) -> Path:
        """Put a copy with the same Git registration at the source name. Return the checked folder."""
        saved = self.root / "saved-checkout"
        _ = self.source.rename(saved)
        _ = shutil.copytree(saved, self.source, symlinks=True)
        _ = (self.source / "other.txt").write_text("other work")
        return saved

    def test_moves_keep_a_checkout_that_replaced_the_checked_one(self) -> None:
        lock = cast(Callable[[Path, staff.StaffId], bool], getattr(unit_move, "_lock_move"))
        for move in (unit_move.move_idle_folder, unit_move.move_folder):
            with self.subTest(move=move.__name__), saved_fixture(self.root) as restore, ExitStack() as recovery:
                _ = recovery.callback(restore)
                saved: list[Path] = []

                def replace_after_check(folder: Path, unit: staff.StaffId, *, saved: list[Path] = saved) -> bool:
                    locked = lock(folder, unit)
                    saved.append(self.replace_source())
                    return locked

                with (FolderSessionFixture(self.owner, live=False).installed(),
                      mock.patch.object(unit_move, "_lock_move", side_effect=replace_after_check),
                      self.assertRaisesRegex(OSError, "the move source changed")):
                    _ = move(self.owner.id, self.destination, branch=unit_move.KeepBranch.CURRENT)
                self.assertEqual((self.source / "other.txt").read_text(), "other work")
                self.assertFalse(os.path.lexists(self.destination))
                self.assertEqual([(folder / "other.txt").exists() for folder in saved], [False])
                self.assertEqual(staff.by_id(self.owner.id), self.owner)

    def test_a_move_repairs_git_after_a_stop_before_the_repair(self) -> None:
        # From another depth, a relative pointer leads to no Git folder.
        destination = self.source.parent / "moved" / self.source.name
        for move in (unit_move.move_idle_folder, unit_move.move_folder):
            for relative in (False, True):
                with (self.subTest(move=move.__name__, relative=relative), saved_fixture(self.root) as restore,
                      ExitStack() as recovery):
                    _ = recovery.callback(restore)
                    stop_before_git_repair(self.owner.id, self.source, destination, relative=relative)
                    self.assertIn(f"worktree {self.source}\n", self.git("worktree", "list", "--porcelain"))
                    with FolderSessionFixture(self.owner, live=False).installed():
                        self.assertTrue(move(self.owner.id, destination, branch=unit_move.KeepBranch.CURRENT))
                    listed = self.git("worktree", "list", "--porcelain")
                    self.assertIn(f"worktree {destination}\n", listed)
                    self.assertNotIn(f"worktree {self.source}\n", listed)
                    self.assertEqual(self.git("rev-parse", "--show-toplevel", cwd=destination), str(destination))
                    self.assertEqual(staff.by_id(self.owner.id), replace(self.owner,
                        worktree=staff.PresentWorktree(remote.local_machine(), destination)))

    def test_a_move_repairs_git_when_staff_names_the_destination_or_a_link(self) -> None:
        destination = self.source.parent / "moved" / self.source.name
        link = self.source.with_name("checkout-link")
        for staff_path in (destination, link):
            with self.subTest(staff_path=staff_path.name), saved_fixture(self.root) as restore, ExitStack() as recovery:
                _ = recovery.callback(restore)
                link.symlink_to(self.source)
                stop_before_git_repair(self.owner.id, self.source, destination, relative=False)
                row = staff.set_worktree(self.owner.id, staff.PresentWorktree(remote.local_machine(), staff_path),
                                         expected=self.owner.worktree)
                with FolderSessionFixture(row, live=False).installed():
                    self.assertTrue(unit_move.move_folder(row.id, destination))
                listed = self.git("worktree", "list", "--porcelain")
                self.assertIn(f"worktree {destination}\n", listed)
                self.assertNotIn(f"worktree {self.source}\n", listed)
                self.assertNotIn("locked", listed)
                self.assertEqual(staff.by_id(row.id), replace(row,
                    worktree=staff.PresentWorktree(remote.local_machine(), destination)))

    @contextmanager
    def git_that_replaces(self, words: str, action: str) -> Generator[None]:
        """Run the shell action instead of each Git command that contains the words."""
        real_git = shutil.which("git")
        assert real_git is not None
        tools = self.root / "tools"
        tools.mkdir(exist_ok=True)
        wrapper = tools / "git"
        _ = wrapper.write_text(f'#!/bin/sh\ncase "$*" in *"{words}"*) {action};; esac\nexec {real_git} "$@"\n')
        wrapper.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}):
            yield

    def test_a_double_repair_failure_tells_how_to_repair_git(self) -> None:
        destination = self.source.parent / "moved" / self.source.name
        entry = git_files.at(self.source).git_dir
        _ = (self.source / ".git").write_text(f"gitdir: {os.path.relpath(entry, self.source)}\n")
        # Git writes the new registration, then fails each time.
        action = f"echo '{destination}/.git' > '{entry}/gitdir'; exit 1"
        with FolderSessionFixture(self.owner, live=False).installed():
            with self.git_that_replaces("worktree repair", action):
                failed = self.move_folder(destination)
            self.assertEqual(failed.returncode, 1, failed.stderr)
            self.assertIn(f"the checkout is at {self.source}, but its Git registration is wrong. Run the same move again",
                          failed.stderr)
            self.assertIn("the Git lock stays", failed.stderr)
            self.assertTrue(self.source.is_dir())
            repeated = self.move_folder(destination)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        listed = self.git("worktree", "list", "--porcelain")
        self.assertIn(f"worktree {destination}\n", listed)
        self.assertNotIn("locked", listed)
        self.assertEqual(self.git("rev-parse", "--show-toplevel", cwd=destination), str(destination))

    def test_a_git_command_that_hangs_ends_the_move_at_the_command_limit(self) -> None:
        _ = write_config_fixture(self.configuration, "rename_command_timeout_seconds=1\n")
        for hung in ("ls-files", "worktree repair"):
            with self.subTest(hung=hung):
                with self.git_that_replaces(hung, "exec sleep 5"), self.assertRaises(subprocess.TimeoutExpired):
                    _ = unit_move.relocate_linked_checkout(self.source, self.destination,
                                                           worktrees.FolderIdentity.read(self.source))
                self.assertFalse(os.path.lexists(self.destination))
                self.assertIn(f"worktree {self.source}\n", self.git("worktree", "list", "--porcelain"))

    def test_managed_set_worktree_requires_proof_on_both_hosts(self) -> None:
        root = build_folders.build_root().resolve()
        destination = root / "project" / self.owner.name / "new-home"
        destination.mkdir(parents=True)
        peer = "mac" if remote.local_machine() != "mac" else "natedev"
        with self.assertRaisesRegex(staff.StaffRefused, "each checkout host"):
            _ = staff.set_worktree(self.owner.id, staff.PresentWorktree(peer, destination), expected=self.owner.worktree)
        self.assertEqual(staff.by_id(self.owner.id), self.owner)

    def configured_backend(self, family: Literal["claude", "codex"]) -> member_launch.ConfiguredLaunch:
        # Supply a launch policy to test a Codex folder move.
        if family == "codex":
            return member_launch.ConfiguredLaunch(note_file.NumberedAccountLabel("codex", 1),
                                                  member_launch.ModelId("gpt-test"), member_launch.Effort("high"))
        return member_launch.configured_launch(self.owner.id)

    def move_folder(self, destination: Path | None = None) -> subprocess.CompletedProcess[str]:
        arguments = ["move-folder", "--unit", str(self.owner.id), "--to", str(destination or self.destination)]
        return invoke_cli(unit_move, lambda: unit_move.main(arguments), arguments, dict(os.environ), self.checkout)

    def assert_moved(self, backend: FolderSessionFixture) -> None:
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(self.source))
        self.assertTrue((self.destination / ".git").is_file())
        self.assertEqual(self.git("branch", "--show-current", cwd=self.destination), "cargo-liner-source")
        self.assertEqual(self.git("rev-parse", "--show-toplevel", cwd=self.destination), str(self.destination))
        current = staff.by_id(self.owner.id)
        assert current is not None
        self.assertEqual(current,
            replace(self.owner, worktree=staff.PresentWorktree(remote.local_machine(), self.destination), home=current.home))
        self.assertEqual((self.destination / "kept.txt").read_text(), "Keep this work.\n")
        for row in backend.starts:
            self.assertEqual(row.current_session, self.owner.current_session)
            self.assertEqual(row.worktree, staff.PresentWorktree(remote.local_machine(), self.destination))

    def assert_finished_rerun(self, backend: FolderSessionFixture) -> None:
        before = file_versions(self.root)
        starts, stops = backend.starts.copy(), backend.stops.copy()
        result = self.move_folder()
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "unchanged\n", ""))
        self.assertEqual(file_versions(self.root), before)
        self.assertEqual((backend.starts, backend.stops), (starts, stops))

    def managed_destination(self) -> Path:
        root = self.root / "worktrees"
        build = self.root / "build"
        _ = write_config_fixture(Path(self.env["CONF_DIR"]) / "build_folders.conf",
            f"roots.workspace={root}\nroots.build={build}\nroots.build.natedev={build}\n")
        return build_folders.worktree_path(build_folders.repo_word(self.source), self.old_name, "edit")

    def test_managed_unit_move_leaves_no_old_path(self) -> None:
        destination = self.managed_destination()
        backend = FolderSessionFixture(self.owner, live=False)
        with mock.patch.dict(os.environ, {"WORKTREES_STATE_DIR": str(self.root / "worktree-state")}), backend.installed():
            result = self.move_folder(destination)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(os.path.lexists(self.source))
            self.assertEqual(worktrees.moved_launch_folder(self.source / "docs"), destination / "docs")

    def test_move_folder_records_the_destination_branch(self) -> None:
        destination = self.managed_destination()
        backend = FolderSessionFixture(self.owner, live=False)
        with mock.patch.dict(os.environ, {"WORKTREES_STATE_DIR": str(self.root / "worktree-state")}), backend.installed():
            prior = worktrees.new_record(self.source, "", self.checkout, self.git("rev-parse", "HEAD", cwd=self.source),
                                         str(self.owner.id), "main")
            worktrees.write_record(prior)
            result = self.move_folder(destination)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            # Nate: "i don't want links at the old path".
            self.assertFalse(os.path.lexists(self.source))
            moved = worktrees.checkout_record(destination)
            self.assertIsNotNone(moved)
            assert moved is not None
            expected = self.git("symbolic-ref", "--short", "HEAD", cwd=destination)
            self.assertEqual(moved.branch, expected)
            self.assertEqual(moved.owner, prior.owner)
            self.assertEqual(moved.merge_branch, prior.merge_branch)
            self.assertIsNone(worktrees.checkout_record(self.source))

    def test_move_folder_without_a_record_allows_phase_reservation(self) -> None:
        from scripts.direct import phase_reservation

        destination = self.managed_destination()
        word = build_folders.repo_word(self.source)
        main = self.home / "rust" / word
        _ = self.checkout.rename(main)
        self.checkout: Path = main
        _ = self.git("worktree", "repair", str(self.source))
        write_main_checkout_fixture(Path(self.env["CONF_DIR"]), word, main)
        owner = self.owner
        backend = FolderSessionFixture(owner, live=False)
        with mock.patch.dict(os.environ, {"WORKTREES_STATE_DIR": str(self.root / "worktree-state")}), backend.installed():
            self.assertIsNone(worktrees.checkout_record(self.source))
            result = self.move_folder(destination)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            # Nate: "i don't want links at the old path".
            self.assertFalse(os.path.lexists(self.source))
            moved = staff.by_id(owner.id)
            assert moved is not None and isinstance(moved.worktree, staff.PresentWorktree)
            self.assertEqual(moved.worktree.path, destination)
            phase_reservation._require_model_worktree(moved.worktree.path, moved.name)  # pyright: ignore[reportPrivateUsage]

    def test_move_folder_refuses_a_detached_checkout(self) -> None:
        destination = self.managed_destination()
        _ = self.git("switch", "--detach", cwd=self.source)
        backend = FolderSessionFixture(self.owner, live=False)
        with backend.installed():
            result = self.move_folder(destination)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("the checkout has no branch (detached HEAD)", result.stderr)
        self.assertTrue(self.source.is_dir())
        self.assertFalse(destination.exists())

    def test_move_processes_inside_keeps_only_the_directors_pane_ancestors(self) -> None:
        shell, wrapper, director, child, other_shell, above_pane = 998030, 998040, 998041, 998042, 998050, 998020
        parents = {os.getpid(): 1, shell: above_pane, wrapper: shell, director: wrapper,
                   child: director, other_shell: shell, above_pane: 1}
        def parent(pid: int) -> int:
            return parents.get(pid, 0)
        for extra in ((), (other_shell,)):
            with (
                self.subTest(unrelated_shell=bool(extra)),
                mock.patch.object(unit_move, "processes_inside", return_value=[shell, wrapper, director, child, above_pane, *extra]),
                mock.patch.object(pane_record, "process_parent", side_effect=parent),
                mock.patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("claude", (director,))),
                mock.patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
                    pane_reader.EnvironmentThread(self.owner.current_session), "fixture-start", {})),
                mock.patch.object(pane_reader, "herdr_place_of", return_value=herdr.HerdrPlace("agents", "w1:p1")),
                mock.patch.object(pane_record, "pane_shell_pid", return_value=shell),
            ):
                self.assertEqual(unit_move.move_processes_inside(self.owner, self.source), [above_pane, *extra])

        worker = fixture_worker("unknown-worker", self.owner.id)

        def conversation(identity: str) -> herdr.LiveConversation | herdr.UnknownConversation:
            if identity == worker.current_session:
                return herdr.UnknownConversation("fixture worker evidence is unavailable")
            return herdr.LiveConversation("claude", (director,))

        for extra in ((), (other_shell,)):
            with (
                self.subTest(worker="unknown", unrelated_shell=bool(extra)),
                mock.patch.object(unit_move, "processes_inside", return_value=[shell, wrapper, director, child, *extra]),
                mock.patch.object(pane_record, "process_parent", side_effect=parent),
                mock.patch.object(herdr, "read_conversation", side_effect=conversation),
                mock.patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
                    pane_reader.EnvironmentThread(self.owner.current_session), "fixture-start", {})),
                mock.patch.object(pane_reader, "herdr_place_of", return_value=herdr.HerdrPlace("agents", "w1:p1")),
                mock.patch.object(pane_record, "pane_shell_pid", return_value=shell),
            ):
                self.assertEqual(unit_move.move_processes_inside(self.owner, self.source, preserved_workers=[worker]), list(extra))

    def test_move_processes_inside_skips_only_idle_retained_pane_shells(self) -> None:
        # List 777: the bare zsh of a stopped worker's pane blocked a postmaster rename.
        shell = 998060
        cases: tuple[tuple[str, bool, bool, dict[str, str], list[int]], ...] = (
            ("idle retained", True, False, {}, []),
            ("busy retained", True, True, {}, [shell]),
            ("idle other pane", False, False, {}, [shell]),
            ("idle director", False, False, {"staff_id": self.owner.id}, []),
            ("idle director session", False, False, {"session_id": self.owner.current_session}, []),
            ("busy director", False, True, {"staff_id": self.owner.id}, [shell]),
            ("other session", False, False, {"session_id": "other"}, [shell]),
        )
        for label, retained, children, launch, expected in cases:
            with (
                self.subTest(label),
                mock.patch.object(unit_move, "processes_inside", return_value=[shell]),
                mock.patch.object(pane_record, "process_parent", return_value=1),
                mock.patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
                mock.patch.object(pane_reader, "herdr_place_of", return_value=herdr.HerdrPlace("agents", "w2:p1")),
                mock.patch.object(pane_record, "read", return_value={"w2:p1": launch} if launch else {}),
                mock.patch.object(pane_record, "pane_shell_pid", return_value=shell),
                mock.patch.object(unit_move, "_has_children", return_value=children),
                mock.patch.object(unit_move, "_retained_worker_panes",
                                  return_value=frozenset({"w2:p1"} if retained else {"w2:p9"})),
            ):
                self.assertEqual(unit_move.move_processes_inside(self.owner, self.source), expected)

    def test_running_work_names_the_pane_of_a_blocking_process(self) -> None:
        runs = unit_move.FolderMoveRuns((), (), (), ())
        record = staff.StaffSnapshot((self.owner,))
        places = {998070: herdr.HerdrPlace("agents", "w2:p1"), 998071: pane_reader.NotInHerdr()}
        with mock.patch.object(pane_reader, "herdr_place_of", side_effect=places.__getitem__):
            self.assertEqual(unit_move.running_work(self.owner, record, self.source, runs, (998070, 998071)),
                             ("process 998070 in pane w2:p1", "process 998071"))

    def test_managed_move_reuses_the_git_entry_after_a_partial_move(self) -> None:
        root = self.root / "worktrees"
        _ = write_config_fixture(Path(self.env["CONF_DIR"]) / "build_folders.conf",
            f"roots.workspace={root}\n"
            + f"roots.build={self.root / 'build'}\nroots.build.natedev={self.root / 'build'}\n")
        repo = build_folders.repo_word(self.source)
        destination = build_folders.worktree_path(repo, self.old_name, "edit").resolve()
        destination.parent.mkdir(parents=True)
        saved_entry = unit_move.checkout_folders(self.source).git_dir
        _ = self.git("worktree", "move", str(self.source), str(destination))
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(self.source))
        layout = unit_move.worktree_destination(destination, destination)
        api = mock.Mock(return_value=destination)
        with mock.patch.object(unit_move, "managed_move_api", return_value=api):
            retry = unit_move.prepare_checkout_move(self.source, destination, destination, layout)
            self.assertEqual(retry(), destination)
        api.assert_called_once_with(self.source, repo, self.old_name, "edit")
        self.assertEqual(unit_move.checkout_folders(destination).git_dir, saved_entry)

    def test_running_work_translates_the_detached_commands_saved_folder(self) -> None:
        from scripts.agents import detached_run_process
        from scripts.worktree import worktree_records

        old = self.root / "former"
        supervisor = self.root / "supervisor.json"
        _ = supervisor.write_text(json.dumps({"pid": 123, "label": "saved run", "cwd": str(old)}))
        runs = unit_move.FolderMoveRuns((), (), (supervisor,), ())
        record = staff.StaffSnapshot((self.owner,))
        with (mock.patch.object(worktree_records, "resolve_saved_path", return_value=self.source) as resolve,
              mock.patch.object(detached_run_process, "supervises", return_value=True) as supervises):
            self.assertEqual(unit_move.running_work(self.owner, record, self.source, runs, ()), ("saved run",))
        resolve.assert_called_once_with(old)
        supervises.assert_called_once_with(123, supervisor)

    def test_pending_managed_rename_finishes_with_a_live_or_stopped_director(self) -> None:
        old = self.managed_destination()
        new = old.parent.with_name(self.new_name) / old.name
        old.parent.mkdir(parents=True)
        _ = self.git("worktree", "move", str(self.source), str(old))
        owner = staff.set_worktree(self.owner.id, staff.PresentWorktree(remote.local_machine(), old),
                                   expected=self.owner.worktree)
        project = self.home / ".claude/projects" / worktree_links.project_folder(old)
        project.mkdir(parents=True)
        _ = (project / "conversation.jsonl").write_text("history")
        shell, pid = 998040, 998041
        place = herdr.HerdrPlace("agents", "w1:p1")
        native = pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(owner.current_session), "fixture-start", {})

        def parent(child: int) -> int:
            return shell if child == pid else 1

        with mock.patch.dict(os.environ, {"WORKTREES_STATE_DIR": str(self.root / "worktree-state")}):
            pending = unit_move.prepare_rename(owner, new, self.new_name, self.new_name)
            renamed = staff.rename(owner.id, self.new_name)
            for live in (True, False):
                session = herdr.LiveConversation("claude", (pid,)) if live else herdr.StoppedConversation()
                starts = (worktree_links.SessionStart("director", pid, (old,)),) if live else ()
                with (self.subTest(live=live), saved_fixture(self.root) as restore, ExitStack() as scope,
                      mock.patch.object(herdr, "read_conversation", return_value=session),
                      mock.patch.object(pane_reader, "native_process", return_value=native),
                      mock.patch.object(pane_reader, "herdr_place_of", return_value=place),
                      mock.patch.object(pane_record, "pane_shell_pid", return_value=shell),
                      mock.patch.object(pane_record, "read", return_value={place.pane: {"staff_id": owner.id}}),
                      mock.patch.object(pane_record, "process_parent", side_effect=parent),
                      mock.patch.object(unit_move, "_has_children", return_value=live),
                      mock.patch.object(unit_move, "_retained_worker_panes", return_value=frozenset()),
                      mock.patch.object(unit_move, "processes_inside", return_value=[shell, pid] if live else [shell]),
                      mock.patch.object(worktree_links, "live_session_starts", return_value=worktree_links.SessionStarts(starts, ()))):
                    _ = scope.callback(restore)
                    self.assertEqual(unit_move.pending_rename(owner.id), pending)
                    with redirect_stdout(io.StringIO()) as output:
                        self.assertTrue(unit_move.continue_rename(renamed, pending))
                    line = f"{renamed.name}: the folder moved while its session runs; when it is idle, run agents restart --all --only {owner.id}"
                    self.assertEqual(output.getvalue().splitlines().count(line), int(live))
                    self.assertFalse(os.path.lexists(old))
                    self.assertEqual(self.git("branch", "--show-current", cwd=new), self.new_name)
                    self.assertEqual(staff.by_id(owner.id), replace(renamed, worktree=staff.PresentWorktree(remote.local_machine(), new)))
                    self.assertIsNone(unit_move.pending_rename(owner.id))
                    current = project if live else project.with_name(worktree_links.project_folder(new))
                    self.assertEqual((current / "conversation.jsonl").read_text(), "history")

    def test_managed_rename_moves_the_existing_output_with_the_unit(self) -> None:
        workspace = self.root / "worktrees"
        build = self.root / "build"
        _ = write_config_fixture(Path(self.env["CONF_DIR"]) / "build_folders.conf",
            f"roots.workspace={workspace}\nroots.build={build}\nroots.build.natedev={build}\n")
        repo = build_folders.repo_word(self.source)
        old = build_folders.worktree_path(repo, self.old_name, "edit")
        new = build_folders.worktree_path(repo, self.new_name, "edit")
        old.parent.mkdir(parents=True)
        _ = self.git("worktree", "move", str(self.source), str(old))
        owner = staff.set_worktree(self.owner.id, staff.PresentWorktree(remote.local_machine(), old),
                                   expected=self.owner.worktree)
        old_build = build_folders.unit_folder(repo, self.old_name)
        new_build = build_folders.unit_folder(repo, self.new_name)
        output = old_build / old.name
        output.mkdir(parents=True)
        _ = (output / "artifact").write_text("cached")
        saved_entry = unit_move.checkout_folders(old).git_dir

        def finish(*, director_pids: frozenset[int]) -> None:
            self.assertFalse(director_pids)
            self.assertTrue(output.is_dir())
            self.assertFalse(new_build.exists())
            _ = old_build.rename(new_build)
            new.parent.mkdir()
            _ = self.git("worktree", "move", "--force", "--force", str(old), str(new))
            old.parent.rmdir()
            _ = staff.set_worktree(owner.id, replace(cast(staff.PresentWorktree, owner.worktree), path=new),
                                   expected=owner.worktree)

        check_available = mock.Mock(side_effect=FileExistsError("destination is occupied"))
        hold_copy_allocations = mock.Mock(return_value=nullcontext())
        hold_outputs = mock.Mock(return_value=nullcontext())
        finish_move = mock.Mock(side_effect=finish)
        transaction = mock.Mock(check_available=check_available, hold_copy_allocations=hold_copy_allocations,
                                hold_outputs=hold_outputs, finish=finish_move)
        with (mock.patch.object(unit_move, "unit_folder_rename", return_value=transaction) as rename,
              mock.patch.object(unit_move, "managed_move_api") as single_checkout_move,
              mock.patch.object(unit_move, "worktree_busy", return_value=False)):
            with self.assertRaisesRegex(FileExistsError, "destination is occupied"):
                _ = unit_move.prepare_rename(owner, new, unit_move.KeepBranch.CURRENT, self.new_name)
            self.assertIsNone(unit_move.pending_rename(owner.id))
            finish_move.assert_not_called()
            check_available.side_effect = None
            pending = unit_move.prepare_rename(owner, new, unit_move.KeepBranch.CURRENT, self.new_name)
            _ = staff.rename(owner.id, self.new_name)
            self.assertTrue(unit_move.move_idle_folder(owner.id, pending.destination, branch=pending.branch))
            self.assertEqual(rename.call_args_list, [mock.call(old, new)] * 3)
            hold_copy_allocations.assert_called_once()
            hold_outputs.assert_called_once()
            finish_move.assert_called_once()
            single_checkout_move.assert_not_called()
        self.assertFalse(old_build.exists())
        self.assertEqual((new_build / new.name / "artifact").read_text(), "cached")
        self.assertEqual(unit_move.checkout_folders(new).git_dir, saved_entry)

    def test_processes_inside_reads_the_selected_process_root(self) -> None:
        process_root = self.root / "selected-proc"
        process_root.mkdir()
        alias = self.root / "old-source"
        alias.symlink_to(self.source, target_is_directory=True)
        for pid, cwd in ((41, str(alias)), (23, str(self.source / "child")),
                         (17, str(self.source) + "-other"), (31, str(self.source) + " (deleted)")):
            process = process_root / str(pid)
            process.mkdir()
            (process / "cwd").symlink_to(cwd)
        with (mock.patch.dict(os.environ, {"HERDR_PROC": str(process_root)}),
              mock.patch.object(sys, "platform", "linux")):
            self.assertEqual(unit_move.processes_inside(self.source), [23, 31, 41])

    def test_folder_move_carries_the_pending_branch_rename(self) -> None:
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted), saved_fixture(self.root) as restore, ExitStack() as scope:
                _ = scope.callback(restore)
                pending = unit_move.prepare_rename(self.owner, self.source, "requested", self.owner.name)
                if interrupted:
                    _ = self.git("worktree", "lock", "--reason", f"staff:{self.owner.id}", str(self.source))
                    _ = self.git("worktree", "move", "--force", "--force", str(self.source), str(self.destination))
                backend = FolderSessionFixture(self.owner, live=False)
                with backend.installed():
                    result = self.move_folder()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_moved(backend)
                self.assertEqual(unit_move.pending_rename(self.owner.id),
                                 pending._replace(source=self.destination, destination=self.destination))

    def test_running_unit_stops_moves_and_resumes_current_session(self) -> None:
        from scripts.agents import detached_run_process
        from scripts.lib import unit_runs

        with saved_fixture(self.root) as restore:
            for pending in ("", "rename", "native director and caller", "wrapped native director", "late detached command", "late pane worker",
                            "late run path", "late run path with lock"):
                with self.subTest(pending=pending), ExitStack() as scope:
                    restore()
                    if pending == "rename" or pending == "late run path with lock":
                        _ = self.git("worktree", "lock", "--reason", f"staff:{self.owner.id}", str(self.source))
                    backend = FolderSessionFixture(self.owner, live=True)
                    _ = scope.enter_context(mock.patch.object(unit_runs, "run_roots", return_value=(self.root / "runs",)))
                    path = self.root / "runs" / "current" / "detached_runs" / "late.json"
                    if pending == "native director and caller":
                        caller = os.getpid()
                        parents = {caller: 998042, 998042: 998041, 998043: 998041, 998041: 998040, 998040: 1}
                        def parent(pid: int) -> int:
                            return parents.get(pid, 0)
                        _ = scope.enter_context(mock.patch.object(unit_move, "processes_inside",
                            return_value=[caller, 998040, 998041, 998042, 998043]))
                        _ = scope.enter_context(mock.patch.object(pane_record, "process_parent", side_effect=parent))
                        _ = scope.enter_context(mock.patch.object(herdr, "read_conversation",
                            return_value=herdr.LiveConversation("claude", (998041,))))
                        _ = scope.enter_context(mock.patch.object(pane_reader, "native_process",
                            return_value=pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(self.owner.current_session),
                                "fixture-start", {})))
                    if pending == "wrapped native director":
                        parents = {os.getpid(): 1, 998041: 998042, 998042: 998040, 998040: 1, 998043: 998041}
                        def director_parent(pid: int) -> int:
                            return parents.get(pid, 0)
                        def conversation(_identity: str) -> herdr.LiveConversation | herdr.StoppedConversation:
                            return herdr.LiveConversation("claude", (998041,)) if backend.live else herdr.StoppedConversation()
                        _ = scope.enter_context(mock.patch.object(unit_move, "processes_inside",
                            return_value=[998040, 998041, 998042, 998043]))
                        _ = scope.enter_context(mock.patch.object(pane_record, "process_parent", side_effect=director_parent))
                        _ = scope.enter_context(mock.patch.object(herdr, "read_conversation", side_effect=conversation))
                        _ = scope.enter_context(mock.patch.object(pane_reader, "native_process",
                            return_value=pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(self.owner.current_session),
                                "fixture-start", {})))
                        _ = scope.enter_context(mock.patch.object(pane_reader, "herdr_place_of",
                            return_value=herdr.HerdrPlace("agents", "w1:p1")))
                        _ = scope.enter_context(mock.patch.object(pane_record, "pane_shell_pid", return_value=998040))
                    workers = [fixture_worker("late-implementation", self.owner.id)] if pending == "late pane worker" else []
                    late_owners = [fixture_member("unit", name="late-run-owner", parent=self.owner.parent,
                        worktree=staff.PresentWorktree(remote.local_machine(), self.root / "other-worktree"))
                        ] if pending.startswith("late run path") else []
                    run = self.source / "late-run"
                    lock = Path(self.git("rev-parse", "--absolute-git-dir", cwd=self.source)) / "locked"
                    refusal_files: dict[str, tuple[bytes, int]] = {}
                    appeared = False
                    original_owner = staff.by_id(self.owner.id)
                    assert original_owner is not None
                    before = file_versions(self.root)

                    def stop(row: staff.StaffRow, client: object) -> bool:
                        nonlocal appeared
                        stopped = backend.stop(row, client)
                        appeared = True
                        if pending == "late detached command":
                            write_text_atomic(path, json.dumps({"status": "running", "pid": 998201,
                                "label": "late fixture gate", "command": ["cat", str(self.source / "kept.txt")]}))
                        if late_owners:
                            run.mkdir()
                            _ = staff.set_run(late_owners[0].id, staff.OpenRun(run))
                            refusal_files.update(file_versions(self.root))
                            if pending == "late run path":
                                _ = refusal_files.pop(str(lock.relative_to(self.root)), None)
                        return stopped

                    def observe(rows: Iterable[staff.StaffRow], _record: staff.StaffSnapshot) -> list[staff.StaffRow]:
                        return [row for row in rows if row.id == self.owner.id and backend.live
                                or appeared and any(row.id == worker.id for worker in workers)]

                    with backend.installed(), ExitStack() as running_scope:
                        if pending.startswith("late "):
                            _ = running_scope.enter_context(mock.patch.object(restart, "stop_row", side_effect=stop))
                            _ = running_scope.enter_context(mock.patch.object(restart, "live_members", side_effect=observe))
                            _ = running_scope.enter_context(mock.patch.object(detached_run_process, "supervises", return_value=True))
                        if pending == "native director and caller":
                            arguments = ["move-folder", "--unit", str(self.owner.id), "--to", str(self.destination)]
                            result = invoke_cli(unit_move, lambda: unit_move.main(arguments), arguments,
                                                dict(os.environ), self.source)
                        else:
                            result = self.move_folder()
                        if late_owners:
                            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                            self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                            self.assertIn(str(run), result.stderr)
                        else:
                            self.assertEqual((result.returncode, result.stderr), (0, ""))
                        self.assertEqual(backend.stops, [self.owner.current_session])
                        self.assertEqual(len(backend.starts), 1)
                        if pending.startswith("late "):
                            self.assertTrue(self.source.is_dir())
                            self.assertFalse(self.destination.exists())
                            self.assertEqual(staff.by_id(self.owner.id), original_owner)
                            self.assertTrue(backend.live)
                            if late_owners:
                                self.assertEqual(lock.exists(), pending == "late run path with lock")
                                self.assertEqual(file_versions(self.root), refusal_files)
                                self.assertEqual(staff.by_id(late_owners[0].id), replace(late_owners[0], run=staff.OpenRun(run)))
                            else:
                                after = file_versions(self.root)
                                _ = after.pop(str(path.relative_to(self.root)), None)
                                self.assertEqual(after, before)
                                lines = [line for line in result.stdout.splitlines() if "deferred" in line]
                                self.assertEqual(len(lines), 1, result.stdout)
                                self.assertIn(workers[0].name if workers else "late fixture gate", lines[0])
                        else:
                            self.assert_moved(backend)
                            self.assert_finished_rerun(backend)

    def test_resume_in_a_new_pane_closes_the_old_terminal_and_keeps_a_reused_pane(self) -> None:
        from scripts.herdr import pane_reader, herdr

        restore = self.enterContext(saved_fixture(self.root))
        for resumed_pane, close_fails in (("w1:p3", False), ("w1:p1", False), ("", False), ("w1:p3", True)):
            restore()
            with self.subTest(resumed_pane=resumed_pane, close_fails=close_fails):
                backend = FolderSessionFixture(self.owner, live=True)
                panes: list[pane_reader.PaneIdentity] = [
                    {"pane_id": "w1:p1", "terminal_id": "old-terminal", "workspace_id": "w1",
                     "session_id": self.owner.current_session},
                    {"pane_id": "w1:p2", "terminal_id": "sibling-terminal", "workspace_id": "w1",
                     "session_id": None},
                ]

                def start(row: staff.StaffRow, record: staff.StaffSnapshot, client: object) -> str:
                    _ = backend.start(row, record, client)
                    panes[0]["session_id"] = None
                    return resumed_pane

                with (backend.installed(), mock.patch.object(restart, "start_row", side_effect=start),
                      mock.patch.object(pane_reader.HerdrReader, "panes", side_effect=lambda: panes.copy()),
                      mock.patch.object(herdr.Herdr, "close_retained_pane",
                                        side_effect=OSError("fixture close failed") if close_fails else None) as close):
                    result = self.move_folder()
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assert_moved(backend)
                    self.assertEqual(backend.stops, [self.owner.current_session])
                    self.assertEqual(len(backend.starts), 1)
                    self.assertTrue(backend.live)
                    self.assertEqual(close.call_args_list,
                        [mock.call("w1:p1", terminal="old-terminal")] if resumed_pane == "w1:p3" else [])
                    if close_fails:
                        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                        self.assertIn("fixture close failed", result.stderr)
                    else:
                        self.assertEqual(result.stderr, "")
                    self.assert_finished_rerun(backend)

    def test_history_and_launch_files_keep_their_bytes_and_times(self) -> None:
        files = (self.records / "agents.json", self.root / "runs/mesh_roster.json",
                 self.root / "runs/progress_history_state.json",
                 self.root / "history.jsonl")
        text = json.dumps({"session_id": self.owner.current_session, "cwd": str(self.source),
                           "branch": "cargo-liner-source", "queued_message": "Keep this task"}) + "\n"
        for path in files:
            path.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(path, text)
        before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in files]
        backend = FolderSessionFixture(self.owner, live=True)
        with backend.installed():
            result = self.move_folder()
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assert_moved(backend)
            self.assertEqual([(path.read_bytes(), path.stat().st_mtime_ns) for path in files], before)
            self.assert_finished_rerun(backend)

    def test_stopped_unit_with_a_closed_pane_stays_stopped(self) -> None:
        from scripts.agents import detached_run_process
        from scripts.lib import unit_runs

        restore = self.enterContext(saved_fixture(self.root))
        for state in ("idle", "pane worker", "detached command", "detached cwd", "finished live supervisor"):
            with self.subTest(state=state), ExitStack() as scope:
                restore()
                backend = FolderSessionFixture(self.owner, live=False)
                _ = scope.enter_context(backend.installed())
                _ = scope.enter_context(mock.patch.object(unit_move, "processes_inside", return_value=[]))
                _ = scope.enter_context(mock.patch.object(unit_runs, "run_roots", return_value=(self.root / "runs",)))
                if state == "pane worker":
                    worker = fixture_worker("running-implementation", self.owner.id)
                    def live_worker_members(rows: Iterable[staff.StaffRow], _record: staff.StaffSnapshot) -> list[staff.StaffRow]:
                        return [row for row in rows if row.id == worker.id]
                    _ = scope.enter_context(mock.patch.object(restart, "live_members",
                        side_effect=live_worker_members))
                    evidence = worker.name
                else:
                    evidence = "fixture gate"
                    path = self.root / "runs" / "other-unit" / "detached_runs" / "gate.json"
                    if state != "idle":
                        write_text_atomic(path, json.dumps({"status": "finished" if state == "finished live supervisor" else "running", "pid": 998201,
                            "label": evidence, "command": ["sh", "-c", f"cat '{self.source}/kept.txt'"]
                                if state != "detached cwd" else ["echo", "fixture"],
                            "cwd": str(self.source) if state == "detached cwd" else str(self.checkout)}))
                    _ = scope.enter_context(mock.patch.object(detached_run_process, "supervises", return_value=True))
                before = file_versions(self.root)
                result = self.move_folder()
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                if state in ("pane worker", "detached command", "detached cwd", "finished live supervisor"):
                    self.assertTrue(self.source.is_dir())
                    self.assertFalse(self.destination.exists())
                    self.assertEqual(staff.by_id(self.owner.id), self.owner)
                    self.assertEqual(file_versions(self.root), before)
                    lines = [line for line in result.stdout.splitlines() if "deferred" in line]
                    self.assertEqual(len(lines), 1, result.stdout)
                    self.assertIn(evidence, lines[0])
                else:
                    self.assert_moved(backend)
                    self.assert_finished_rerun(backend)
                self.assertEqual((backend.starts, backend.stops), ([], []))
                self.assertFalse(backend.live)

    def test_run_paths_inside_the_worktree_refuse_without_changes(self) -> None:
        from scripts.lib import unit_runs

        restore = self.enterContext(saved_fixture(self.root))
        for source in ("staff run", "dispatch record", "supervisor record", "other member run", "other member dispatch"):
            with self.subTest(source=source):
                restore()
                run = self.source / "run"
                run.mkdir()
                owner = self.owner
                if source.startswith("other member"):
                    owner = fixture_member("unit", name="other", parent=self.owner.parent,
                        worktree=staff.PresentWorktree(remote.local_machine(), self.root / "other-worktree"))
                if source in ("staff run", "other member run"):
                    _ = staff.set_run(owner.id, staff.OpenRun(run))
                    evidence = run
                elif source in ("dispatch record", "other member dispatch"):
                    worker = fixture_worker("implementation", owner.id)
                    evidence = run / "progress_history_state.json"
                    write_text_atomic(evidence, "{}")
                    link = self.staff_file.parent / "dispatches" / str(worker.id)
                    link.parent.mkdir(parents=True, exist_ok=True)
                    link.symlink_to(evidence)
                else:
                    evidence = run / "supervisor.json"
                    write_text_atomic(evidence, json.dumps({"status": "finished", "pid": 998201}))
                    link = self.root / "runs" / "other-unit" / "detached_runs" / "gate.json"
                    link.parent.mkdir(parents=True, exist_ok=True)
                    link.symlink_to(evidence)
                before = file_versions(self.root)
                backend = FolderSessionFixture(self.owner, live=False)
                with (backend.installed(),
                      mock.patch.object(unit_runs, "run_roots", return_value=(self.root / "runs",))):
                    result = self.move_folder()
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                self.assertIn(str(evidence), result.stderr)
                self.assertEqual(file_versions(self.root), before)
                self.assertTrue(self.source.is_dir())
                self.assertFalse(self.destination.exists())
                self.assertEqual((backend.starts, backend.stops), ([], []))

    def test_f002_stopped_unit_at_destination_rerun_changes_nothing(self) -> None:
        _ = self.git("worktree", "move", "--force", "--force", str(self.source), str(self.destination))
        moved = staff.set_worktree(self.owner.id, staff.PresentWorktree(remote.local_machine(), self.destination),
                                  expected=self.owner.worktree)
        backend = FolderSessionFixture(moved, live=False)
        before = file_versions(self.root)
        with backend.installed():
            result = self.move_folder()
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "unchanged\n", ""))
        self.assertEqual(file_versions(self.root), before)
        self.assertEqual(staff.by_id(self.owner.id), moved)
        self.assertEqual((backend.starts, backend.stops), ([], []))
        self.assertFalse(backend.live)

    def test_missing_launch_record_finishes_the_move_without_writing_one(self) -> None:
        backend = FolderSessionFixture(self.owner, live=True)
        self.assertEqual(list(self.records.iterdir()), [])
        with backend.installed():
            result = self.move_folder()
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assert_moved(backend)
            self.assertEqual(list(self.records.iterdir()), [])
            self.assertEqual(len(backend.starts), 1)
            self.assert_finished_rerun(backend)

    def test_normal_codex_launch_moves_without_a_claude_launch_record(self) -> None:
        self.transcript("codex")
        backend = FolderSessionFixture(self.owner, live=True)
        with backend.installed():
            result = self.move_folder()
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assert_moved(backend)
            self.assertEqual(backend.resumes, [("codex", ["resume", self.owner.current_session])])
            self.assert_finished_rerun(backend)

    def test_real_restart_resumes_each_family_in_the_destination_and_keeps_the_terminal(self) -> None:
        from scripts.herdr import pane_reader, herdr
        from scripts.message import sessions
        from scripts.accounts import accounts

        kinds: tuple[Literal["claude", "codex"], ...] = ("claude", "codex")
        for kind in kinds:
            with self.subTest(kind=kind), saved_fixture(self.root) as restore:
                self.transcript(kind)
                backend = FolderSessionFixture(self.owner, live=True)
                real_start = restart.start_row
                self.publish_session_process(kind, live=True)
                panes: list[pane_reader.PaneIdentity] = [{"pane_id": "w1:p1", "workspace_id": "w1",
                    "terminal_id": "kept-terminal", "label": self.owner.name, "session_id": self.owner.current_session}]
                resumed: list[tuple[str, list[str]]] = []
                def loaded_sessions(path: Path, **_options: object) -> list[codex_daemon.DaemonSession]:
                    if kind != "codex" or not backend.live or path.parent.parent != self.home / ".codex":
                        return []
                    folder = self.destination if resumed else self.source
                    return [codex_daemon.DaemonSession(self.owner.current_session, str(folder), "idle", user_thread=True)]

                def liveness(identity: str) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
                    self.assertEqual(identity, self.owner.current_session)
                    return sessions.LiveSessionProcess(998041) if backend.live and kind == "claude" else sessions.SessionNotLive()
                def conversation(identity: str, _family: str = "", *,
                                 codex: herdr.CodexConversations | None = None,
                                 kind: Literal["claude", "codex"] = kind,
                                 ) -> herdr.LiveConversation | herdr.StoppedConversation:
                    del codex
                    self.assertEqual(identity, self.owner.current_session)
                    return herdr.LiveConversation(kind, (998041,)) if backend.live else herdr.StoppedConversation()
                def stop(row: staff.StaffRow, client: object, *, kind: Literal["claude", "codex"] = kind) -> bool:
                    stopped = backend.stop(row, client)
                    self.publish_session_process(kind, live=False)
                    return stopped
                def prepare(identity: str, folder: str, environment: dict[str, str],
                            unset: frozenset[str]) -> herdr.PreparedAgentEnvironment:
                    self.assertEqual((identity, folder), (self.owner.current_session, str(self.destination)))
                    return herdr.PreparedAgentEnvironment(Path(folder), environment, unset)
                def launch(session: str, target: herdr.NewTab | herdr.SplitPane | herdr.ExistingPane,
                           environment: herdr.PreparedAgentEnvironment, family: str, arguments: list[str],
                           opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt, timeout: int, *, agent: str,
                           reported_unknown: str = "", codex: herdr.CodexConversations | herdr.CodexLaunchRead = herdr.CodexLaunchRead.CURRENT,
                           client: herdr.Herdr | herdr.LaunchClientSource = herdr.LaunchClientSource.NEW,
                           configured: member_launch.ConfiguredLaunch | member_launch.LaunchWithoutStaff =
                           member_launch.LAUNCH_WITHOUT_STAFF,
                           kind: Literal["claude", "codex"] = kind) -> herdr.AgentLaunched:
                    _ = (session, opening, timeout, agent, codex, client)
                    self.assertIsInstance(configured, member_launch.ConfiguredLaunch)
                    self.assertEqual(reported_unknown, "")
                    self.assertFalse(backend.live)
                    self.assertEqual(target, herdr.ExistingPane("w1:p1", "kept-terminal"))
                    self.assertEqual(environment.directory, self.destination)
                    self.assertIn(self.owner.current_session, arguments)
                    self.assertNotIn(str(self.owner.id), arguments)
                    self.assertEqual(family, kind)
                    resumed.append((family, arguments.copy()))
                    backend.live = True
                    self.publish_session_process(kind, live=True)
                    return herdr.AgentLaunched("w1:p1", herdr.PromptSubmissionNotRequired())
                def process_info(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
                    del deadline
                    self.assertEqual(arguments, ("pane", "process-info", "--pane", "w1:p1"))
                    pid = 998041 if backend.live else 998040
                    argv = [kind, "--resume" if kind == "claude" else "resume", self.owner.current_session] if backend.live else ["zsh"]
                    return {"process_info": {"shell_pid": 998040, "foreground_process_group_id": pid,
                        "foreground_processes": [{"pid": pid, "name": kind if backend.live else "zsh", "argv": argv}]}}
                configured = self.configured_backend(kind)
                with (backend.installed(), mock.patch.object(restart, "start_row", side_effect=real_start),
                      mock.patch.object(codex_daemon, "loaded_sessions", side_effect=loaded_sessions),
                      mock.patch.object(member_launch, "configured_launch", return_value=configured),
                      mock.patch.object(herdr, "read_conversation", side_effect=conversation),
                      mock.patch.object(restart, "stop_row", side_effect=stop),
                      mock.patch.object(accounts, "role_account", return_value=accounts.NamedAccount("claude1", self.home / ".claude")),
                      mock.patch.object(accounts, "account_dir", return_value=self.home / ".claude"),
                      mock.patch.object(herdr, "trust_claude_launch"),
                      mock.patch.object(sessions, "session_liveness", side_effect=liveness),
                      mock.patch.object(herdr, "prepare_session_environment", side_effect=prepare),
                      mock.patch.object(herdr, "launch_prepared_agent", side_effect=launch),
                      mock.patch.object(herdr, "running_codex_threads", return_value=set()),
                      mock.patch.object(herdr.Herdr, "saved_row_tab", return_value=herdr.ExistingPane("w1:p1", "kept-terminal")),
                      mock.patch.object(pane_reader.HerdrReader, "result", side_effect=process_info),
                      mock.patch.object(pane_reader.HerdrReader, "panes", return_value=panes),
                      mock.patch.object(herdr.Herdr, "pane_activity", return_value=herdr.PaneAtShell()),
                      mock.patch.object(herdr.Herdr, "remember_row_tab")):
                    result = self.move_folder()
                    self.assertEqual((result.returncode, result.stderr), (0, ""))
                    self.assert_moved(backend)
                    self.assertEqual(len(resumed), 1, result.stdout + result.stderr)
                    arguments = resumed[0][1]
                    flag = "--resume" if kind == "claude" else "resume"
                    self.assertEqual(arguments[arguments.index(flag) + 1], self.owner.current_session)
                    self.assertEqual(list(self.records.iterdir()), [])
                    before = file_versions(self.root)
                    rerun = self.move_folder()
                    self.assertEqual((rerun.returncode, rerun.stdout, rerun.stderr), (0, "unchanged\n", ""))
                    self.assertEqual(len(resumed), 1)
                    self.assertEqual(file_versions(self.root), before)
                restore()

    def test_a_foreign_native_session_receives_no_stop_signal(self) -> None:
        from scripts.herdr import herdr
        from scripts.agents import stop_resume

        client = herdr.Herdr("agents")
        panes: list[pane_reader.PaneIdentity] = [{"pane_id": "w1:p1", "workspace_id": "w1", "label": "stale",
                                          "session_id": self.owner.current_session}]
        with (mock.patch.object(client, "panes", return_value=panes),
              mock.patch.object(client, "native_session", return_value="another-native-session"),
              mock.patch.object(stop_resume, "stop") as stop,
              mock.patch.object(os, "kill") as kill):
            self.assertFalse(restart.stop_row(self.owner, client))
        stop.assert_not_called()
        kill.assert_not_called()

    def test_missing_source_does_not_adopt_a_repository_with_another_common_directory(self) -> None:
        _ = self.git("worktree", "remove", "--force", "--force", str(self.source))
        unrelated = self.root / "unrelated-repository"
        unrelated.mkdir()
        _ = self.git("init", "-b", "unrelated", cwd=unrelated)
        _ = self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                     "commit", "--allow-empty", "-m", "unrelated", cwd=unrelated)
        _ = self.git("worktree", "add", "-b", "unrelated-work", str(self.destination), cwd=unrelated)
        self.assertTrue((self.destination / ".git").is_file())
        self.assertNotEqual(self.git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=self.destination),
                            self.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
        before = file_versions(self.root)
        backend = FolderSessionFixture(self.owner, live=False)
        with backend.installed():
            result = self.move_folder()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(file_versions(self.root), before)
        self.assertEqual((backend.starts, backend.stops), ([], []))

    def test_move_reads_only_members_and_defers_their_current_sessions(self) -> None:
        from scripts.herdr import herdr
        from scripts.message import sessions

        worker = fixture_worker("impl1", self.owner.id)
        other = fixture_member("unit", name="other", parent=self.owner.parent,
            worktree=staff.PresentWorktree(remote.local_machine(), self.root / "other-worktree"))
        other_worker = fixture_worker("other-worker", other.id)
        rows = (self.owner, worker, other, other_worker)
        running = {row.id for row in rows}
        events: list[tuple[str, staff.StaffRow]] = []
        def read_conversation(identity: str, _kind: str = "", *,
                              codex: herdr.CodexConversations | None = None) -> herdr.LiveConversation | herdr.StoppedConversation:
            _ = codex
            row = next(row for row in rows if row.current_session == identity)
            return herdr.LiveConversation("claude", (998041,)) if row.id in running else herdr.StoppedConversation()
        def stop(row: staff.StaffRow, _client: object) -> bool:
            events.append(("stop", row))
            running.remove(row.id)
            return True
        def start(row: staff.StaffRow, record: staff.StaffSnapshot, _client: object) -> str:
            self.assertNotIn(row.id, running)
            resolver = session_staff.RowResolver(record)
            self.assertEqual(shutdown_record.row_folder(row, record, resolver=resolver), (remote.local_machine(), self.destination))
            self.assertEqual(row.current_session, self.owner.current_session if row.id == self.owner.id else worker.current_session)
            events.append(("start", row))
            running.add(row.id)
            return "w1:p1" if row.id == self.owner.id else "w1:p2"
        with (mock.patch.object(herdr, "read_conversation", side_effect=read_conversation) as read,
              mock.patch.object(sessions, "running_sessions") as registry,
              mock.patch.object(herdr, "running_codex_threads") as codex,
              mock.patch.object(restart, "stop_row", side_effect=stop),
              mock.patch.object(restart, "start_row", side_effect=start),
              mock.patch.object(os, "kill", side_effect=AssertionError("No real signal is allowed"))):
            result = self.move_folder()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(events, [])
        self.assertIn("folder move deferred", result.stdout)
        self.assertIn(worker.name, result.stdout)
        self.assertEqual(staff.by_id(self.owner.id), self.owner)
        self.assertEqual(staff.by_id(worker.id), worker)
        self.assertEqual(running, {row.id for row in rows})
        registry.assert_not_called()
        codex.assert_not_called()
        self.assertEqual({call.args[0] for call in read.call_args_list},
                         {self.owner.current_session, worker.current_session})
        self.assertTrue(self.source.is_dir())
        self.assertFalse(self.destination.exists())

    def test_unsafe_stop_moves_no_folder_and_sends_no_signal(self) -> None:
        from scripts.agents import shutdown

        for operation in ("move", "rename"):
            with self.subTest(operation=operation), saved_fixture(self.root) as restore, ExitStack() as recovery:
                _ = recovery.callback(restore)
                backend = FolderSessionFixture(self.owner, live=True)
                command = self.move_folder if operation == "move" else self.command
                with (backend.installed(), mock.patch.object(shutdown, "rename_repair_displays", return_value=False),
                      mock.patch.object(shutdown, "rename_send_notice")):
                    with (mock.patch.object(restart, "stop_row", return_value=False) as stop,
                          mock.patch.object(restart, "start_row", return_value="") as start,
                          mock.patch.object(os, "kill") as kill):
                        result = command()
                    self.assertEqual(result.returncode, 0, result.stderr)
                    if operation == "move":
                        self.assertIn("stop is incomplete", result.stderr)
                        self.assertTrue(self.source.is_dir())
                        self.assertFalse(self.destination.exists())
                        self.assertEqual(staff.by_id(self.owner.id), self.owner)
                    else:
                        self.assertEqual(result.stderr, "")
                        # Nate: "i don't want links at the old path".
                        self.assertFalse(os.path.lexists(self.source))
                        self.assertTrue(self.destination.is_dir())
                        stop.assert_not_called()
                        start.assert_not_called()
                        self.assertTrue(backend.live)
                    kill.assert_not_called()
                    retry = command()
                    self.assertEqual(retry.returncode, 0, retry.stderr)
                    expected_name = self.new_name if operation == "rename" else self.old_name
                    self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name=expected_name,
                        former_names=(self.owner.name,) if operation == "rename" else (),
                        worktree=staff.PresentWorktree(remote.local_machine(), self.destination)))
                    self.assertEqual(self.git("branch", "--show-current", cwd=self.destination),
                                     expected_name if operation == "rename" else f"cargo-liner-{expected_name}")

    def test_unsafe_resume_sends_no_keystroke_or_second_session(self) -> None:
        from scripts.herdr import pane_reader, herdr
        from scripts.message import sessions as native_sessions
        from scripts.accounts import accounts

        client = herdr.Herdr("agents")
        proc = Path(os.environ["HERDR_PROC"])
        panes: list[pane_reader.PaneIdentity] = [{"pane_id": "w1:p1", "session_id": self.owner.current_session,
                                          "terminal_id": "kept-terminal", "workspace_id": "w1", "label": self.owner.name}]
        with (mock.patch.object(accounts, "role_account", return_value=accounts.NamedAccount("claude1", self.home / ".claude")),
              mock.patch.object(accounts, "account_dir", return_value=self.home / ".claude"),
              mock.patch.object(herdr, "trust_claude_launch"),
              mock.patch.object(client, "saved_row_tab", return_value=herdr.NewTab("w1", self.owner.name)),
              mock.patch.object(client, "panes", return_value=panes),
              mock.patch.object(client, "pane_activity", return_value=herdr.PaneRunning(("editor",))),
              mock.patch.object(pane_reader, "PROGRAM_TIMEOUT_SECONDS", 0),
              mock.patch.object(herdr, "check_target", wraps=herdr.check_target) as target,
              mock.patch.object(client, "result", return_value={"process_info": {"shell_pid": 998040, "foreground_process_group_id": 998099,
                  "foreground_processes": [{"pid": 998099, "name": "claude", "argv": ["claude"]}]}}),
              mock.patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
                  pane_reader.EnvironmentThread(self.owner.current_session), "fixture-start", {})),
              mock.patch.object(herdr, "start_agent") as agent_start,
              mock.patch.object(client, "run") as typed,
              mock.patch.object(herdr, "Herdr", return_value=client),
              mock.patch.object(herdr, "open_tab") as second):
            for live in (native_sessions.SessionNotLive(), native_sessions.LiveSessionProcess(998099)):
                self.publish_session_process("claude", live=isinstance(live, native_sessions.LiveSessionProcess), pid=998099)
                foreground_test_support.write_argv(proc, 998099, ["claude"], parent=998040, only_missing=True)
                with self.subTest(live=live), mock.patch.object(native_sessions, "session_liveness", return_value=live):
                    with (mock.patch.object(restart, "session_launch", return_value=("claude", {}, ["--resume", self.owner.current_session])),
                          mock.patch.object(herdr, "launch_prepared_agent", wraps=herdr.launch_prepared_agent) as launch,
                          mock.patch.object(herdr, "prepare_session_environment", return_value=herdr.PreparedAgentEnvironment(self.source, {}))):
                        if isinstance(live, native_sessions.SessionNotLive):
                            with self.assertRaisesRegex(herdr_types.HerdrFailure, "other live work"):
                                _ = restart.start_row(self.owner, staff.snapshot(), client)
                        else:
                            _ = restart.start_row(self.owner, staff.snapshot(), client)
                    self.assertEqual(launch.call_count, int(isinstance(live, native_sessions.SessionNotLive)))
            target.assert_called_once()
            typed.assert_not_called()
            second.assert_not_called()
            agent_start.assert_not_called()


    def test_running_unit_defers_with_its_worker_command(self) -> None:
        self.test_move_reads_only_members_and_defers_their_current_sessions()

    def test_held_move_lock_refuses_without_stopping_or_moving(self) -> None:
        import fcntl

        backend = FolderSessionFixture(self.owner, live=True)
        before = file_versions(self.root)
        lock = self.staff_file.parent / "rows" / f"{self.owner.id}.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        with lock.open("a") as handle, backend.installed():
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.move_folder()
        self.assertEqual(result.returncode, 1)
        self.assertIn("operation", result.stderr)
        self.assertTrue(self.source.is_dir())
        self.assertFalse(self.destination.exists())
        self.assertEqual((backend.starts, backend.stops), ([], []))
        self.assertEqual(file_versions(self.root), before)

    def test_existing_destination_reports_git_error_and_resumes_the_stopped_session(self) -> None:
        backend = FolderSessionFixture(self.owner, live=True)
        _ = self.destination.write_text("Keep the destination.\n")
        before = file_versions(self.root)
        with backend.installed(), mock.patch.object(unit_move, "git", wraps=unit_move.git) as command:
            result = self.move_folder()
        self.assertEqual(result.returncode, 1)
        self.assertIn("destination already exists", result.stderr)
        command.assert_not_called()
        self.assertTrue(self.source.is_dir())
        self.assertEqual(staff.by_id(self.owner.id), self.owner)
        self.assertEqual(self.destination.read_text(), "Keep the destination.\n")
        self.assertEqual((backend.stops, backend.starts), ([], []))
        self.assertTrue(backend.live)
        self.assertEqual(file_versions(self.root), before)

    def test_missing_launch_record_prints_one_line_and_finishes_the_move(self) -> None:
        self.test_missing_launch_record_finishes_the_move_without_writing_one()


    def test_crash_after_git_move_finishes_staff_paths_and_starts_the_unit(self) -> None:
        for step in ("move", "publish"):
            with self.subTest(step=step), saved_fixture(self.root) as restore, ExitStack() as recovery:
                _ = recovery.callback(restore)
                backend = FolderSessionFixture(self.owner, live=False)
                _ = self.git("worktree", "lock", "--reason", f"staff:{self.owner.id}", str(self.source))
                _ = self.git("worktree", "move", "--force", "--force", str(self.source), str(self.destination))
                if step == "publish":
                    _ = staff.set_worktree(self.owner.id, staff.PresentWorktree(remote.local_machine(), self.destination),
                                       expected=self.owner.worktree)
                with backend.installed():
                    result = self.move_folder()
                    self.assertEqual((result.returncode, result.stderr), (0, ""))
                    self.assert_moved(backend)
                    self.assertEqual((backend.stops, backend.starts, backend.live), ([], [], False))
                    self.assert_finished_rerun(backend)
                    second = self.root / "second-destination"
                    _ = unit_move.move_folder(self.owner.id, second)
                    current = staff.by_id(self.owner.id)
                    assert current is not None
                    self.assertEqual(current.worktree, staff.PresentWorktree(remote.local_machine(), second))
                    self.assertEqual((second / "kept.txt").read_text(), "Keep this work.\n")

    def test_unknown_pane_identity_does_not_stop_a_different_conversation(self) -> None:
        self.test_a_foreign_native_session_receives_no_stop_signal()

    def test_unsafe_resume_keeps_the_pane_and_reports_the_reason(self) -> None:
        self.test_unsafe_resume_sends_no_keystroke_or_second_session()

    def test_complete_unknown_folder_move_reports_once_with_or_without_a_launch(self) -> None:
        for kind in ("claude", "codex"):
            for retained in (False, True):
                with self.subTest(kind=kind, retained=retained), saved_fixture(self.root) as restore:
                    if retained:
                        pane_record.write("agents", pane_record.launch("w1:p1", str(self.owner.current_session),
                            str(self.source), {"CLAUDE_CONFIG_DIR": str(self.home / ".claude")}, [kind]))
                    before = file_versions(self.records)
                    current = staff.by_id(self.owner.id)
                    assert current is not None
                    unknown = herdr.UnknownConversation("source (conversation unreadable)")
                    with (mock.patch.object(herdr, "read_conversation", return_value=unknown),
                          mock.patch.object(sessions, "running_sessions", return_value=[]),
                          mock.patch.object(herdr, "running_codex_threads", return_value=set()),
                          mock.patch.object(restart, "stop_row") as stop,
                          mock.patch.object(restart, "start_row") as start,
                          mock.patch.object(os, "kill") as killed):
                        result = self.move_folder()
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("anomaly: source (conversation unreadable); not blocking", result.stderr)
                    stop.assert_not_called()
                    start.assert_not_called()
                    killed.assert_not_called()
                    # Nate: "i don't want links at the old path".
                    self.assertFalse(os.path.lexists(self.source))
                    self.assertTrue(self.destination.exists())
                    self.assertEqual(staff.by_id(self.owner.id), replace(current,
                        worktree=staff.PresentWorktree(remote.local_machine(), self.destination)))
                    self.assertEqual(file_versions(self.records), before)
                    restore()

    def test_unknown_folder_reader_never_proves_stopped_or_authorizes_a_signal(self) -> None:
        client = herdr.Herdr("agents")
        unknown = herdr.UnknownConversation("source (conversation unreadable)")
        codex = herdr.CodexConversations({}, ())
        with (mock.patch.object(herdr, "codex_conversations", return_value=codex),
              mock.patch.object(herdr, "read_conversation", return_value=unknown) as read,
              mock.patch.object(sessions, "running_sessions", return_value=[]),
              mock.patch.object(herdr, "running_codex_threads", return_value=set()) as threads,
              mock.patch.object(os, "kill") as killed, redirect_stderr(io.StringIO()) as output):
            self.assertEqual(restart.live_rows(staff.StaffSnapshot((self.owner,)), client), restart.PartialLiveRows([]))
        read.assert_called_once_with(self.owner.current_session, codex=threads.call_args.kwargs["codex"])
        killed.assert_not_called()
        self.assertEqual(output.getvalue().splitlines(), [
            "anomaly: source (conversation unreadable); not blocking"])

    def test_unknown_folder_resume_continues_only_through_the_target_guard(self) -> None:
        use_default_code_mode()
        client = herdr.Herdr("agents")
        unknown = herdr.UnknownConversation("source (conversation unreadable)")
        target = herdr.NewTab("w1", self.owner.name)
        prepared = herdr.PreparedAgentEnvironment(self.source, {})
        configured = self.configured_backend("codex")
        with (mock.patch.object(member_launch, "configured_launch", return_value=configured),
              mock.patch.object(herdr, "read_conversation", return_value=unknown),
              mock.patch.object(restart, "session_launch", return_value=("codex", {}, ["resume", self.owner.current_session])),
              mock.patch.object(client, "saved_row_tab", return_value=target),
              mock.patch.object(client, "panes", return_value=[]),
              mock.patch.object(herdr, "prepare_session_environment", return_value=prepared),
              mock.patch.object(herdr, "launch_prepared_agent", side_effect=herdr_types.HerdrFailure("target retained")) as guard,
              redirect_stderr(io.StringIO()) as output):
            with self.assertRaisesRegex(herdr_types.HerdrFailure, "target retained"):
                _ = restart.start_row(self.owner, staff.snapshot(), client)
        guard.assert_called_once()
        self.assertEqual(guard.call_args.kwargs["reported_unknown"], unknown.reason)
        self.assertEqual(guard.call_args.args[1], target)
        self.assertEqual(output.getvalue().splitlines(), [
            "anomaly: source (conversation unreadable); not blocking"])

    def test_unknown_folder_resume_retains_a_pane_without_a_terminal(self) -> None:
        client = herdr.Herdr("agents")
        panes: list[pane_reader.PaneIdentity] = [{"pane_id": "w1:p1", "session_id": self.owner.current_session,
                                          "workspace_id": "w1", "label": self.owner.name}]
        unknown = herdr.UnknownConversation("source (conversation unreadable)")
        before = file_versions(self.records)
        configured = self.configured_backend("codex")
        with (mock.patch.object(member_launch, "configured_launch", return_value=configured),
              mock.patch.object(herdr, "read_conversation", return_value=unknown),
              mock.patch.object(restart, "session_launch", return_value=("codex", {}, ["resume", self.owner.current_session])),
              mock.patch.object(client, "saved_row_tab", return_value=herdr.ExistingPane("w1:p1", "")),
              mock.patch.object(client, "panes", return_value=panes),
              mock.patch.object(herdr, "prepare_session_environment", return_value=herdr.PreparedAgentEnvironment(self.source, {})),
              mock.patch.object(client, "result", return_value={"process_info": {"shell_pid": 998040,
                  "foreground_process_group_id": 998041, "foreground_processes": [{"pid": 998041,
                      "name": "codex", "argv": ["codex", "resume", self.owner.current_session]}]}}),
              mock.patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(
                  pane_reader.PaneSessionReport(self.owner.current_session), "fixture-start", {})),
              mock.patch.object(client, "run") as typed,
              mock.patch.object(client, "remember_row_tab"),
              mock.patch.object(herdr, "Herdr", return_value=client),
              mock.patch.object(pane_reader, "PROGRAM_TIMEOUT_SECONDS", 0),
              mock.patch.object(herdr, "start_agent") as start,
              mock.patch.object(herdr, "open_tab") as second,
              redirect_stderr(io.StringIO()) as output):
            self.assertEqual(restart.start_row(self.owner, staff.snapshot(), client), "w1:p1")
        typed.assert_not_called()
        start.assert_not_called()
        second.assert_not_called()
        self.assertEqual(output.getvalue().count("anomaly: source"), 1)
        self.assertIn("terminal is unknown; target retained", output.getvalue())
        self.assertEqual(file_versions(self.records), before)

    def test_stopped_folder_reader_sends_no_signal_for_either_runtime(self) -> None:
        for kind in ("claude", "codex"):
            with self.subTest(kind=kind), saved_fixture(self.root) as restore:
                self.transcript(kind)
                backend = FolderSessionFixture(self.owner, live=False)
                with backend.installed(), mock.patch.object(os, "kill") as killed:
                    result = self.move_folder()
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                killed.assert_not_called()
                self.assertFalse(backend.live)
                self.assertEqual((backend.starts, backend.stops), ([], []))
                restore()


    def test_stopped_unit_with_a_closed_pane_moves_records_without_starting(self) -> None:
        self.test_stopped_unit_with_a_closed_pane_stays_stopped()

    def test_live_codex_folder_move_keeps_thread_pane_and_terminal_despite_old_launch_marks(self) -> None:
        self.test_real_restart_resumes_each_family_in_the_destination_and_keeps_the_terminal()

    def test_open_phase_running_unit_resumes_in_the_moved_folder(self) -> None:
        history = self.root / "history.jsonl"
        _ = history.write_text(json.dumps({"event_type": "phase_started",
            "phase_instance_id": "phase-one", "phase_id": "1"}) + "\n")
        before = (history.read_bytes(), history.stat().st_mtime_ns)
        self.test_running_unit_stops_moves_and_resumes_current_session()
        self.assertEqual((history.read_bytes(), history.stat().st_mtime_ns), before)

    def test_open_phase_paused_unit_starts_after_the_move(self) -> None:
        history = self.root / "history.jsonl"
        _ = history.write_text(json.dumps({"event_type": "phase_started",
            "phase_instance_id": "phase-one", "phase_id": "1"}) + "\n")
        before = (history.read_bytes(), history.stat().st_mtime_ns)
        self.test_stopped_unit_with_a_closed_pane_stays_stopped()
        self.assertEqual((history.read_bytes(), history.stat().st_mtime_ns), before)

    def test_stopped_move_starts_the_unit_without_renaming(self) -> None:
        self.test_stopped_unit_with_a_closed_pane_stays_stopped()

    def test_rerun_starts_a_director_that_is_down_after_staff_publication(self) -> None:
        backend = FolderSessionFixture(self.owner, live=False)
        _ = self.git("worktree", "move", "--force", "--force", str(self.source), str(self.destination))
        _ = staff.set_worktree(self.owner.id, staff.PresentWorktree(remote.local_machine(), self.destination),
                               expected=self.owner.worktree)
        with backend.installed(), mock.patch.object(restart, "stop_row") as stop:
            result = self.move_folder()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(result.stdout.endswith("unchanged\n"))
            stop.assert_not_called()
            self.assertEqual((backend.stops, backend.starts, backend.live), ([], [], False))
            self.assert_finished_rerun(backend)

    def test_a_stop_wait_at_its_limit_writes_one_stop_line(self) -> None:
        _ = write_config_fixture(self.configuration, "rename_run_stop_wait_seconds=1\n")
        backend = FolderSessionFixture(self.owner, live=True)
        wait_for_rows = cast(Callable[..., bool], getattr(unit_move, "_wait_folder_rows"))

        def stops_never_seen(observe: Callable[[], set[staff.StaffId]], wanted: set[staff.StaffId], *,
                             running: bool) -> bool:
            return wait_for_rows(observe, wanted, running=running) if running else False

        with (backend.installed(), mock.patch.object(unit_move, "_wait_folder_rows", side_effect=stops_never_seen),
              mock.patch.object(limit_stops, "record") as stop):
            result = self.move_folder()
        self.assertIn("stop is incomplete", result.stderr)
        stop.assert_called_once_with(limit_stops.ConfigLimit("production", "rename_run_stop_wait_seconds"), 1.0,
                                     f"folder move of {self.owner.name}: its sessions did not stop")

    def test_incomplete_stop_report_still_starts_a_director_that_has_exited(self) -> None:
        backend = FolderSessionFixture(self.owner, live=True)
        def incomplete(row: staff.StaffRow, client: object) -> bool:
            _ = backend.stop(row, client)
            return False
        with backend.installed(), mock.patch.object(restart, "stop_row", side_effect=incomplete):
            result = self.move_folder()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("stop is incomplete", result.stderr)
        self.assertEqual(backend.stops, [self.owner.current_session])
        self.assertEqual(len(backend.starts), 1)
        self.assertTrue(backend.live)
        self.assertTrue(self.source.exists())
        self.assertFalse(self.destination.exists())
        self.assertEqual(backend.starts[0].worktree, self.owner.worktree)

    def test_live_director_with_several_retained_launches_restarts_its_current_session(self) -> None:
        current = pane_record.launch("w1:p1", str(self.owner.current_session), str(self.source),
            {"CLAUDE_CONFIG_DIR": str(self.home / ".claude")}, ["claude", "--resume", self.owner.current_session])
        previous = current.copy()
        previous.update(pane_id="w1:p9", session_id=str(self.owner.id), ended=True)
        pane_record.save("agents", {"w1:p1": current, "w1:p9": previous})
        before = file_versions(self.records)
        self.test_running_unit_stops_moves_and_resumes_current_session()
        self.assertEqual(file_versions(self.records), before)

    def test_folder_move_defers_and_keeps_a_live_idle_worker(self) -> None:
        world = PaneWorld()
        world.setup(self)
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home / ".claude")})))
        write_text_atomic(self.root / "conf/production.conf", self.configuration.read_text())
        idle = fixture_worker("idle", self.owner.id)
        world.add(self.owner, "w1:p0")
        world.add(idle, "w1:p1")
        backend = FolderSessionFixture(self.owner, live=True)
        real_start = restart.start_row

        def live_members(rows: Iterable[staff.StaffRow], _record: staff.StaffSnapshot) -> list[staff.StaffRow]:
            identities = {world.processes[pid].current_identity for pid, _, _ in world.foreground.values()}
            return [row for row in rows if row.current_session in identities]

        def start(row: staff.StaffRow, record: staff.StaffSnapshot, client: herdr.Herdr) -> str:
            if row.kind == "worker":
                return real_start(row, record, client)
            pane = backend.start(row, record, client)
            world.activate(row.current_session, "w1:p0", "claude")
            return pane

        def stop(row: staff.StaffRow, client: herdr.Herdr) -> bool:
            if row.id == self.owner.id:
                _ = backend.stop(row, client)
            return world.stop(row, client)

        with (mock.patch.object(restart, "live_members", side_effect=live_members),
              mock.patch.object(restart, "stop_row", side_effect=stop),
              mock.patch.object(restart, "start_row", side_effect=start),
              mock.patch.object(herdr, "read_conversation", return_value=herdr.StoppedConversation()),
              mock.patch.object(pane_reader.HerdrReader, "panes", wraps=world.panes),
              mock.patch.object(os, "kill", side_effect=world.signal)):
            result = self.move_folder()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertTrue(self.source.is_dir())
        self.assertFalse(self.destination.exists())
        self.assertEqual(staff.by_id(self.owner.id), self.owner)
        self.assertEqual(staff.by_id(idle.id), idle)
        self.assertEqual((backend.starts, backend.stops), ([], []))
        self.assertTrue(backend.live)
        self.assertIn("folder move deferred", result.stdout)
        self.assertIn(idle.name, result.stdout)
        self.assertIn("w1:p0", world.foreground)
        self.assertIn("w1:p1", world.foreground)
        self.assertEqual(world.launches, [])

    def test_folder_move_keeps_the_same_worker_thread_and_staff_folder(self) -> None:
        self.test_move_reads_only_members_and_defers_their_current_sessions()




@final
class ShowrunnerFolderMoveTests(FolderRenameFixture):
    timer_state = "ENABLED=1\nNEXT_DUE=300\nLAST_SENT=10\nLAST_RESTART=0\nLAST_TARGET=\n"
    paused_timer_state = timer_state.replace("ENABLED=1", "ENABLED=0") + "PAUSED=1\n"
    doc_relative = Path("docs/fixture-production.md")
    log_relative = Path("logs/production.log")
    old_checkout = Path()
    new_checkout = Path()
    doc = Path()
    document = ""
    account = Path()
    transcript_folder = Path()
    update_timer = Path()
    other_timer = Path()
    target_timer = Path()
    paused_timer = Path()
    unowned_timer = Path()
    state_folder = Path()
    live = True

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.events: list[str] = []
        self.starts: list[tuple[staff.StaffId, Path, str | accounts.AccountSelection]] = []

    @cached_property
    def showrunner(self) -> staff.StaffRow:
        runner = fixture_member("showrunner", name="runner", doc=staff.LiveDoc(remote.local_machine(), self.doc),
                                showrunner_log=staff.ShowrunnerLog(self.log_relative))
        runner = staff.update_current_session(runner.current_session,
                                              staff.native_id("3be190e3-c8c5-4807-859c-8a7832dd80a9"))
        return staff.set_home(runner.id, staff.SessionHome(self.account))

    @override
    def setUp(self) -> None:
        super().setUp()
        self.old_checkout = self.home / "rust/cargo-liner-runner"
        _ = self.git("worktree", "add", "-b", "fixture-runner", str(self.old_checkout), "main")
        layout = Path(self.env["CONF_DIR"]) / "build_folders.conf"
        workspace = self.home / "worktrees"
        build = self.root / "build"
        _ = write_config_fixture(layout, f"roots.workspace={workspace}\nroots.build={build}\nroots.build.natedev={build}\n")
        self.new_checkout = build_folders.worktree_path(build_folders.repo_word(self.old_checkout), "runner", "worktree")
        self.doc = self.old_checkout / self.doc_relative
        self.doc.parent.mkdir()
        self.document = (
            "# Fixture production\n"
            f"- **Merge branch:** `fixture-runner`\n"
            f"\nThe initial checkout was `{self.old_checkout}`.\n"
        )
        _ = self.doc.write_text(self.document)
        log = self.old_checkout / self.log_relative
        log.parent.mkdir()
        _ = log.write_text("Keep the production log.\n")
        self.account = self.home / ".claude2"
        self.transcript_folder = self.account / "projects" / worktree_links.project_folder(self.old_checkout)
        self.transcript_folder.mkdir(parents=True)
        _ = (self.transcript_folder / f"{self.showrunner.current_session}.jsonl").write_text("{}\n")
        timer_root = Path(os.environ["NOTIFIER_STATE_DIR"])
        self.update_timer = timer_root / f"showrunner-{self.showrunner.id}"
        self.other_timer = timer_root / f"bevy-upgrade-{self.showrunner.id}"
        self.target_timer = timer_root / "fixture-timer"
        self.paused_timer = timer_root / "paused-timer"
        self.unowned_timer = timer_root / "shared-timer"
        for timer, configuration, state in (
            (self.update_timer, f"TARGET=session:{self.showrunner.id}\nCHECK=check '{self.doc}'\n", self.timer_state),
            (self.other_timer, f"RUN=check '{self.old_checkout}/action'\n", self.timer_state),
            (self.target_timer, f"TARGET=session:{self.showrunner.current_session}\n", self.timer_state),
            (self.paused_timer, f"TARGET=session:{self.showrunner.current_session}\n", self.paused_timer_state),
            (self.unowned_timer, f"RUN=shared-check '{self.old_checkout}/action'\n", self.timer_state),
        ):
            timer.mkdir(parents=True)
            _ = (timer / "conf").write_text(configuration)
            _ = (timer / "state").write_text(state)
            (timer / "lock").touch()
        self.state_folder = Path(os.environ["SHOWRUNNER_STATE_DIR"]) / self.showrunner.id
        state = self.state_folder / "session"
        state.mkdir(parents=True)
        _ = (state / "paths.json").write_text(json.dumps({"checkout": str(self.old_checkout),
                                                         "other": str(self.old_checkout) + "-other"}))
        _ = (self.state_folder / "checkout").write_text(f"{self.old_checkout}\n")
        (state / "log").symlink_to(log)
        (self.state_folder / "document").symlink_to(os.path.relpath(self.doc, self.state_folder))

    def state_snapshot(self) -> dict[Path, bytes | Path | Literal["directory"]]:
        snapshot: dict[Path, bytes | Path | Literal["directory"]] = {}
        for path in (self.state_folder, *self.state_folder.rglob("*")):
            relative = path.relative_to(self.state_folder)
            if path.is_symlink():
                snapshot[relative] = path.readlink()
            elif path.is_dir():
                snapshot[relative] = "directory"
            else:
                snapshot[relative] = path.read_bytes()
        return snapshot

    def move_showrunner(self) -> subprocess.CompletedProcess[str]:
        arguments = ["move-folder", "--unit", str(self.showrunner.id), "--to", str(self.new_checkout)]
        return invoke_cli(unit_move, lambda: unit_move.main(arguments), arguments, dict(os.environ), self.checkout)

    @contextmanager
    def native_session(self, *, fail_at_destination: bool = False) -> Generator[None]:
        def observe(rows: Iterable[staff.StaffRow], _record: staff.StaffSnapshot) -> list[staff.StaffRow]:
            return [row for row in rows if self.live and row.id == self.showrunner.id]

        def stop(row: staff.StaffRow, _client: herdr.Herdr) -> bool:
            self.events.append("stop")
            self.assertEqual(row.current_session, self.showrunner.current_session)
            self.live = False
            return True

        def start(row: staff.StaffRow, record: staff.StaffSnapshot, _client: herdr.Herdr, *,
                  target_account: str | accounts.AccountSelection = "") -> str:
            self.assertFalse(self.live)
            _, folder = shutdown_record.row_folder(row, record)
            self.starts.append((row.current_session, folder, target_account))
            if fail_at_destination and folder == self.new_checkout:
                raise OSError("fixture resume failure")
            self.events.append("resume")
            self.live = True
            return "w1:p1"

        with (mock.patch.object(restart, "live_members", side_effect=observe),
              mock.patch.object(restart, "stop_row", side_effect=stop),
              mock.patch.object(restart, "start_row", side_effect=start),
              mock.patch.object(unit_move, "processes_inside", return_value=[])):
            yield

    def test_showrunner_move_names_ended_background_tasks_to_the_restarted_session(self) -> None:
        # List 921: a move ended four background tasks of the hana session without a word.
        jobs = (worktree_links.BackgroundJob("bgate", "zsh -c gate.py"),)
        openings: list[str] = []

        def start(row: staff.StaffRow, _record: staff.StaffSnapshot, _client: herdr.Herdr, *,
                  target_account: str | accounts.AccountSelection = "",
                  opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt = restart.NO_RESTART_MESSAGE) -> str:
            del target_account
            self.assertEqual(row.id, self.showrunner.id)
            if isinstance(opening, herdr.OpeningPrompt):
                openings.append(opening.text)
            self.live = True
            return "w1:p1"

        def background(session: str) -> tuple[worktree_links.BackgroundJob, ...]:
            return jobs if session == str(self.showrunner.current_session) else ()

        with (self.native_session(), mock.patch.object(restart, "start_row", side_effect=start),
              mock.patch.object(worktree_links, "session_background_jobs", side_effect=background)):
            result = self.move_showrunner()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("info: runner: the move ends background task bgate: zsh -c gate.py", result.stdout)
        self.assertEqual(len(openings), 1)
        self.assertIn("ended its background tasks bgate", openings[0])

    def test_showrunner_move_checks_workers_against_the_moved_document(self) -> None:
        # List 921: worker checks after the move read the old document path.
        worker = fixture_worker("idle-worker", self.showrunner.id)
        failures: list[str] = []

        def observe(rows: Iterable[staff.StaffRow], record: staff.StaffSnapshot) -> list[staff.StaffRow]:
            for row in rows:
                try:
                    _ = shutdown_record.row_folder(row, record)
                except ValueError as error:
                    failures.append(str(error))
            return [row for row in rows if self.live and row.id == self.showrunner.id]

        with self.native_session(), mock.patch.object(restart, "live_members", side_effect=observe):
            result = self.move_showrunner()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(failures, [])
        self.assertFalse(self.doc.exists())
        self.assertEqual(staff.by_id(worker.id), worker)

    def test_showrunner_move_stops_the_session_and_timers_before_git(self) -> None:
        relocate = unit_move.relocate_linked_checkout

        def check_stopped(old: Path, new: Path, identity: worktrees.FolderIdentity) -> Path:
            self.assertFalse(self.live)
            for timer in (self.update_timer, self.other_timer, self.target_timer):
                self.assertIn("ENABLED=0\n", (timer / "state").read_text())
            self.assertEqual((self.unowned_timer / "state").read_text(), self.timer_state)
            self.events.append("move")
            return relocate(old, new, identity)

        with self.native_session(), mock.patch.object(unit_move, "relocate_linked_checkout", side_effect=check_stopped):
            result = self.move_showrunner()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.events, ["stop", "move", "resume"])
        self.assertEqual((self.update_timer / "state").read_text(), self.timer_state)
        self.assertEqual((self.other_timer / "state").read_text(), self.timer_state)
        self.assertEqual((self.target_timer / "state").read_text(), self.timer_state)
        self.assertEqual((self.paused_timer / "state").read_text(), self.paused_timer_state)

    def test_showrunner_move_completes_after_a_stop_before_the_git_repair(self) -> None:
        self.live = False
        doc = staff.LiveDoc(remote.local_machine(), self.new_checkout / self.doc_relative)
        for relative in (False, True):
            with self.subTest(relative=relative), saved_fixture(self.root) as restore, ExitStack() as recovery:
                _ = recovery.callback(restore)
                stop_before_git_repair(self.showrunner.id, self.old_checkout, self.new_checkout, relative=relative)
                with self.native_session():
                    result = self.move_showrunner()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("an earlier move stopped before its end", result.stderr)
                listed = self.git("worktree", "list", "--porcelain")
                self.assertIn(f"worktree {self.new_checkout}\n", listed)
                self.assertNotIn(f"worktree {self.old_checkout}\n", listed)
                self.assertNotIn("locked", listed)
                self.assertEqual(self.git("rev-parse", "--show-toplevel", cwd=self.new_checkout), str(self.new_checkout))
                self.assertEqual(staff.by_id(self.showrunner.id), replace(self.showrunner, doc=doc))
                self.assertFalse(os.path.lexists(self.transcript_folder))

    def test_showrunner_move_names_disabled_timers_after_a_stop_that_follows_the_staff_write(self) -> None:
        self.live = False
        stop_before_git_repair(self.showrunner.id, self.old_checkout, self.new_checkout, relative=False)
        _ = self.git("worktree", "repair", str(self.new_checkout))
        doc = staff.LiveDoc(remote.local_machine(), self.new_checkout / self.doc_relative)
        _ = staff.set_doc(self.showrunner.id, doc, expected=staff.LiveDoc(remote.local_machine(), self.doc))
        _ = (self.update_timer / "state").write_text(self.timer_state.replace("ENABLED=1", "ENABLED=0"))
        with self.native_session():
            result = self.move_showrunner()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("an earlier move stopped before its end", result.stderr)
        self.assertIn(f"agents restart --only {self.showrunner.id}", result.stderr)
        self.assertIn(f"notifier.sh resume {self.update_timer.name}", result.stderr)
        for timer in (self.other_timer, self.paused_timer, self.unowned_timer):
            self.assertNotIn(timer.name, result.stderr)
        self.assertNotIn("locked", self.git("worktree", "list", "--porcelain"))

    def test_a_failed_timer_report_leaves_the_moved_checkout_in_place(self) -> None:
        from scripts.agents import worker_lifecycle

        self.live = False
        stop_before_git_repair(self.showrunner.id, self.old_checkout, self.new_checkout, relative=False)
        for error in (FileNotFoundError("the timer went away"), worker_lifecycle.OperationDeadlineExpired("the deadline ended")):
            with (self.subTest(error=error), self.native_session(),
                  mock.patch.object(unit_move, "_report_interrupted_showrunner_move", side_effect=error)):
                failed = self.move_showrunner()
                self.assertIn(str(error), failed.stderr)
                self.assertTrue(self.new_checkout.is_dir())
                self.assertFalse(os.path.lexists(self.old_checkout))
        with self.native_session():
            result = self.move_showrunner()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        doc = staff.LiveDoc(remote.local_machine(), self.new_checkout / self.doc_relative)
        self.assertEqual(staff.by_id(self.showrunner.id), replace(self.showrunner, doc=doc))
        self.assertNotIn("locked", self.git("worktree", "list", "--porcelain"))

    def test_showrunner_move_preserves_document_timer_conf_and_state(self) -> None:
        document_before = self.doc.read_bytes()
        state_before = self.state_snapshot()
        configs = [timer / "conf" for timer in (
            self.update_timer, self.other_timer, self.target_timer, self.paused_timer, self.unowned_timer)]
        configs_before = {path: path.read_bytes() for path in configs}
        with self.native_session():
            result = self.move_showrunner()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        doc = self.new_checkout / self.doc_relative
        self.assertEqual(self.git("rev-parse", "--show-toplevel", cwd=doc.parent), str(self.new_checkout))
        self.assertEqual(staff.by_id(self.showrunner.id), replace(self.showrunner,
            doc=staff.LiveDoc(remote.local_machine(), doc)))
        self.assertEqual(session_staff.showrunner_folder(doc), self.new_checkout)
        production = production_doc.read_production(self.showrunner.id)
        self.assertEqual(production.log, self.new_checkout / self.log_relative)
        self.assertEqual(production.log.read_text(), "Keep the production log.\n")
        self.assertEqual(doc.read_bytes(), document_before)
        self.assertEqual({path: path.read_bytes() for path in configs}, configs_before)
        self.assertEqual(self.state_snapshot(), state_before)

    def test_showrunner_move_preserves_prose_about_the_log(self) -> None:
        document = self.document + f"Read `{self.old_checkout / self.log_relative}` for the earlier events.\n"
        _ = self.doc.write_text(document)
        before = self.doc.read_bytes()
        with self.native_session():
            result = self.move_showrunner()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.new_checkout / self.doc_relative).read_bytes(), before)

    def test_showrunner_move_renames_the_transcript_for_resume(self) -> None:
        name = f"{self.showrunner.current_session}.jsonl"
        before = (self.transcript_folder / name).read_bytes()
        with self.native_session():
            result = self.move_showrunner()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        project = self.transcript_folder.with_name(worktree_links.project_folder(self.new_checkout))
        self.assertFalse(os.path.lexists(self.transcript_folder))
        self.assertFalse(project.is_symlink())
        self.assertEqual((project / name).read_bytes(), before)
        kind, environment, arguments = restart.session_launch(self.showrunner.current_session, self.showrunner.name)
        self.assertEqual(kind, "claude")
        self.assertEqual(Path(environment["CLAUDE_CONFIG_DIR"]), self.account)
        self.assertEqual(arguments[:2], ["--resume", self.showrunner.current_session])

    def test_showrunner_move_resumes_the_same_session_on_the_same_account(self) -> None:
        with self.native_session():
            result = self.move_showrunner()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.starts, [(self.showrunner.current_session, self.new_checkout,
                                        accounts.NamedAccount("claude2", self.account))])

    def test_showrunner_move_restores_the_transcript_after_a_staff_write_failure(self) -> None:
        name = f"{self.showrunner.current_session}.jsonl"
        before = (self.transcript_folder / name).read_bytes()
        project = self.transcript_folder.with_name(worktree_links.project_folder(self.new_checkout))

        def fail_staff_write(_identity: staff.StaffId, _doc: staff.LiveDoc, *,
                             expected: staff.LiveDoc) -> staff.StaffRow:
            self.assertEqual(expected, self.showrunner.doc)
            self.assertFalse(self.live)
            self.assertFalse(os.path.lexists(self.transcript_folder))
            self.assertEqual((project / name).read_bytes(), before)
            raise OSError("fixture staff write failure")

        with self.native_session(), mock.patch.object(staff, "set_doc", side_effect=fail_staff_write):
            result = self.move_showrunner()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("fixture staff write failure", result.stderr)
        self.assertNotIn("rollback incomplete", result.stderr)
        self.assertEqual(staff.by_id(self.showrunner.id), self.showrunner)
        self.assertFalse(os.path.lexists(self.new_checkout))
        self.assertEqual((self.transcript_folder / name).read_bytes(), before)
        self.assertFalse(os.path.lexists(project))

    def test_showrunner_move_refuses_a_run_inside_the_checkout_before_changes(self) -> None:
        run = self.old_checkout / "run"
        run.mkdir()
        _ = staff.set_run(self.showrunner.id, staff.OpenRun(run))
        before = file_versions(self.root)
        with self.native_session():
            result = self.move_showrunner()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(str(run), result.stderr)
        self.assertEqual(self.events, [])
        self.assertEqual(file_versions(self.root), before)
        self.assertFalse(os.path.lexists(self.new_checkout))

    def check_rollback_stop(self, *, stopped: bool, wait: int, records: int) -> None:
        _ = write_config_fixture(self.configuration, f"rename_run_stop_wait_seconds={wait}\nrename_command_timeout_seconds=60\n")

        def stop_row(_row: staff.StaffRow, _client: herdr.Herdr) -> bool:
            self.live = False
            return not self.starts or stopped

        def wait_for_rows(_observe: object, _wanted: object, *, running: bool) -> bool:
            if not self.starts:
                return True
            if not running:
                clock.return_value = 100 + wait
            return False

        with (self.native_session(), mock.patch.object(restart, "stop_row", side_effect=stop_row),
              mock.patch.object(time, "monotonic", return_value=100) as clock,
              mock.patch.object(unit_move, "_wait_folder_rows", side_effect=wait_for_rows),
              mock.patch.object(limit_stops, "record") as stop):
            result = self.move_showrunner()
        self.assertIn("the session did not stop for rollback", result.stderr)
        self.assertEqual(stop.call_count, records)
        if records:
            self.assertEqual(stop.call_args.args[:2], (limit_stops.ConfigLimit("production", "rename_run_stop_wait_seconds"), wait))
            self.assertIn(self.showrunner.name, cast(str, stop.call_args.args[2]))

    def test_rollback_records_the_stop_wait_limit(self) -> None:
        self.check_rollback_stop(stopped=True, wait=1, records=1)

    def test_rollback_skips_the_record_when_stop_fails(self) -> None:
        self.check_rollback_stop(stopped=False, wait=1, records=0)

    def test_rollback_skips_the_record_for_a_shorter_command_deadline(self) -> None:
        self.check_rollback_stop(stopped=True, wait=60, records=0)

    def test_showrunner_move_rolls_back_after_a_resume_failure(self) -> None:
        transcript = self.transcript_folder / f"{self.showrunner.current_session}.jsonl"
        transcript_before = transcript.read_bytes()
        receipt = production_admission.admission_folder() / f"{self.showrunner.id}.json"
        receipt.parent.mkdir(parents=True)
        original_receipt = json.dumps({"document": str(self.doc), "machine": remote.local_machine(),
                                       "basis": "rollout inventory"})
        _ = receipt.write_text(original_receipt)
        paths = (self.doc, *(timer / name for timer in (self.update_timer, self.other_timer, self.target_timer)
                             for name in ("conf", "state")))
        before = {path: path.read_bytes() for path in paths}
        state_before = self.state_snapshot()
        with self.native_session(fail_at_destination=True):
            result = self.move_showrunner()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("fixture resume failure", result.stderr)
        self.assertNotIn("rollback incomplete", result.stderr)
        self.assertFalse(os.path.lexists(self.new_checkout))
        self.assertEqual(self.git("rev-parse", "--show-toplevel", cwd=self.old_checkout), str(self.old_checkout))
        self.assertEqual(staff.by_id(self.showrunner.id), self.showrunner)
        self.assertEqual(receipt.read_text(), original_receipt)
        self.assertEqual({path: path.read_bytes() for path in paths}, before)
        self.assertEqual(self.state_snapshot(), state_before)
        self.assertFalse(os.path.lexists(self.transcript_folder.with_name(worktree_links.project_folder(self.new_checkout))))
        self.assertFalse(self.transcript_folder.is_symlink())
        self.assertEqual(transcript.read_bytes(), transcript_before)
        self.assertEqual(self.starts, [
            (self.showrunner.current_session, folder, accounts.NamedAccount("claude2", self.account))
            for folder in (self.new_checkout, self.old_checkout)
        ])
        for path in (self.old_checkout, self.doc, self.update_timer / "state"):
            self.assertIn(f"{path}\n", result.stdout)
        self.assertNotIn(str(self.state_folder), result.stdout)
        self.assertTrue(self.live)

    def test_showrunner_move_refuses_an_enrolled_document_before_changes(self) -> None:
        enrolled = self.checkout / self.doc_relative
        enrolled.parent.mkdir()
        _ = enrolled.write_text(self.document + f"- **Repository:** `{self.checkout}`\n"
                                + f"- **Merge checkout:** `{self.checkout}`\n")
        _ = staff.set_doc(self.showrunner.id, staff.LiveDoc(remote.local_machine(), enrolled),
                          expected=self.showrunner.doc)
        before = file_versions(self.root)
        with self.native_session():
            result = self.move_showrunner()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr.splitlines(), [
            "unit_move: runner: move-folder cannot move an enrolled showrunner's main checkout",
        ])
        self.assertEqual(self.events, [])
        self.assertEqual(file_versions(self.root), before)

    def test_showrunner_move_holds_the_checkout_above_its_document(self) -> None:
        settings = Path(self.env["CONF_DIR"]) / "build_folders.conf"
        _ = write_config_fixture(settings, f"roots.workspace={self.old_checkout.parent}\n")
        sibling = self.old_checkout / "sibling"
        sibling.mkdir()
        sibling_names = build_folders.publication_names((sibling,))

        def check_hold(_identity: str) -> Never:
            self.assertTrue(sibling_names)
            with self.assertRaises(build_folders.PublicationNameHeld):
                with build_folders.hold_publication_names(sibling_names, borrow=False):
                    self.fail("the source checkout must hold its sibling directory")
            raise unit_move.RenameRefused("fixture ends before the row lock")

        with (mock.patch.object(staff, "row_operation", side_effect=check_hold),
              self.assertRaisesRegex(unit_move.RenameRefused, "fixture ends before the row lock")):
            _ = unit_move.move_folder(self.showrunner.id, self.new_checkout)
        self.assertTrue(self.doc.exists())
        self.assertFalse(self.new_checkout.exists())

    def test_showrunner_move_leaves_no_old_path(self) -> None:
        with self.native_session():
            result = self.move_showrunner()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.new_checkout / ".git").is_file())
        self.assertFalse(os.path.lexists(self.old_checkout))


class FolderBranchRecoveryTests(FolderRenameFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        from scripts.agents import shutdown

        _ = self.enterContext(mock.patch.object(shutdown, "rename_send_notice"))

    def test_unstarted_rename_requires_the_original_paths_branch_and_unlocked_move(self) -> None:
        for state in ("unstarted", "destination", "branch", "lock", "staff path", "no worktree", "no folder"):
            with self.subTest(state=state), saved_fixture(self.root) as restore, ExitStack() as scope:
                _ = scope.callback(restore)
                row = self.owner
                pending = unit_move.prepare_rename(row, self.destination, "cargo-liner-destination", self.new_name)
                if state == "destination":
                    self.destination.mkdir()
                elif state == "branch":
                    _ = self.git("branch", "-m", pending.branch, cwd=self.source)
                elif state == "lock":
                    _ = self.git("worktree", "lock", "--reason", f"staff:{row.id}", str(self.source))
                elif state == "staff path":
                    row = staff.set_worktree(row.id, staff.PresentWorktree(remote.local_machine(), self.destination),
                                             expected=row.worktree)
                elif state == "no worktree":
                    row = replace(row, worktree=staff.WorktreeUnfilled())
                elif state == "no folder":
                    _ = self.git("worktree", "remove", str(self.source))
                before = file_versions(self.root)
                self.assertEqual(unit_move.rename_unstarted(staff.snapshot(), row, pending), state == "unstarted")
                self.assertEqual(file_versions(self.root), before)

    def test_startup_rename_clears_an_unstarted_record_without_moving_or_restarting(self) -> None:
        from scripts.agents import shutdown

        source = self.source.with_name("hana_catalyst-startup")
        destination = source.with_name("hana_catalyst-startup-unit")
        _ = self.git("worktree", "move", str(self.source), str(source))
        _ = self.git("branch", "-m", "tool-based-ui-startup", cwd=source)
        row = staff.set_worktree(self.owner.id, staff.PresentWorktree(remote.local_machine(), source),
                                 expected=self.owner.worktree)
        row = staff.rename(row.id, "startup")
        _ = unit_move.prepare_rename(row, destination, "tool-based-ui-startup-unit", "startup-unit")
        row = fixture_unit_saved_name(row, "startup-unit")
        path = unit_move.rename_move_path(row.id)
        before = path.read_bytes()
        plan = shutdown.rename_plan(str(row.id), "startup")
        self.assertEqual(plan.name, "startup")
        self.assertEqual(path.read_bytes(), before)
        backend = FolderSessionFixture(row, live=True)
        arguments = ["rename", str(row.id), "startup"]
        with backend.installed(), mock.patch.object(shutdown, "rename_repair_displays", return_value=False):
            result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments, dict(os.environ), self.checkout)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(path.exists())
        self.assertEqual(staff.by_id(row.id), replace(row, name="startup", former_names=(*row.former_names, row.name)))
        self.assertTrue(source.is_dir())
        self.assertFalse(destination.exists())
        self.assertEqual(self.git("branch", "--show-current", cwd=source), "startup")
        self.assertEqual(result.stderr.splitlines(), [])
        self.assertEqual((backend.starts, backend.stops), ([], []))
        self.assertTrue(backend.live)

    def test_started_rename_refuses_replacement_during_planning_and_application(self) -> None:
        from scripts.agents import shutdown

        for state in ("destination", "branch", "lock", "maintenance lock", "empty lock", "foreign lock"):
            with self.subTest(state=state), saved_fixture(self.root) as restore, ExitStack() as scope:
                _ = scope.callback(restore)
                pending = unit_move.prepare_rename(self.owner, self.destination, "cargo-liner-destination", self.new_name)
                row = staff.rename(self.owner.id, self.new_name)
                request = shutdown.rename_plan(str(row.id), self.old_name)
                if state == "destination":
                    self.destination.mkdir()
                elif state == "branch":
                    _ = self.git("branch", "-m", pending.branch, cwd=self.source)
                else:
                    reason = {"lock": f"staff:{row.id}", "maintenance lock": "maintenance",
                              "empty lock": "", "foreign lock": "staff:s00000000000"}[state]
                    _ = self.git("worktree", "lock", "--reason", reason, str(self.source))
                before = file_versions(self.root)
                message = f"{row.name}: finish the pending rename to {pending.name}"
                with self.assertRaisesRegex(unit_move.RenameRefused, message):
                    _ = shutdown.rename_plan(str(row.id), self.old_name)
                with self.assertRaisesRegex(unit_move.RenameRefused, message):
                    _ = shutdown.rename_apply_unit(request)
                self.assertEqual(staff.by_id(row.id), row)
                self.assertEqual(unit_move.pending_rename(row.id), pending)
                self.assertEqual(file_versions(self.root), before)

    def test_unstarted_record_allows_the_current_name_or_a_different_name(self) -> None:
        from scripts.agents import shutdown

        for name in (self.old_name, "third"):
            with self.subTest(name=name), saved_fixture(self.root) as restore, ExitStack() as scope:
                _ = scope.callback(restore)
                _ = unit_move.prepare_rename(self.owner, self.destination, "cargo-liner-destination", self.new_name)
                before = file_versions(self.root)
                plan = shutdown.rename_plan(str(self.owner.id), name)
                self.assertEqual(plan.name, name)
                self.assertEqual(file_versions(self.root), before)
                backend = FolderSessionFixture(self.owner, live=False)
                with backend.installed(), mock.patch.object(shutdown, "rename_repair_displays", return_value=False):
                    result = self.command(new=name)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIsNone(unit_move.pending_rename(self.owner.id))
                destination = self.source.with_name(f"cargo-liner-{name}")
                self.assertTrue(destination.is_dir())
                self.assertFalse(self.destination.exists())
                self.assertEqual(self.git("branch", "--show-current", cwd=destination),
                                 name if name != self.owner.name else f"cargo-liner-{name}")
                self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name=name,
                    former_names=(self.owner.name,) if name != self.owner.name else (),
                    worktree=staff.PresentWorktree(remote.local_machine(), destination)))

    def test_pending_rename_finishes_after_a_stop_before_the_git_repair(self) -> None:
        from scripts.agents import shutdown

        branch = "cargo-liner-destination"
        for options in ((), ("--to-branch", branch)):
            with self.subTest(options=options), saved_fixture(self.root) as restore, ExitStack() as recovery:
                _ = recovery.callback(restore)
                _ = unit_move.prepare_rename(self.owner, self.destination, branch, self.new_name)
                row = staff.rename(self.owner.id, self.new_name)
                stop_before_git_repair(row.id, self.source, self.destination, relative=False)
                with (FolderSessionFixture(row, live=False).installed(),
                      mock.patch.object(shutdown, "rename_repair_displays", return_value=False)):
                    result = self.command(*options)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIsNone(unit_move.pending_rename(row.id))
                self.assertIn(f"worktree {self.destination}\n", self.git("worktree", "list", "--porcelain"))
                self.assertEqual(self.git("branch", "--show-current", cwd=self.destination), branch)
                self.assertEqual(staff.by_id(row.id), replace(row,
                    worktree=staff.PresentWorktree(remote.local_machine(), self.destination)))

    def test_unstarted_pending_name_finishes_its_recorded_move(self) -> None:
        from scripts.agents import shutdown

        _ = unit_move.prepare_rename(self.owner, self.destination, "cargo-liner-destination", self.new_name)
        row = staff.rename(self.owner.id, self.new_name)
        backend = FolderSessionFixture(row, live=False)
        with backend.installed(), mock.patch.object(shutdown, "rename_repair_displays", return_value=False):
            result = self.command()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(unit_move.pending_rename(row.id))
        # Nate: "i don't want links at the old path".
        self.assertFalse(os.path.lexists(self.source))
        self.assertTrue(self.destination.is_dir())
        self.assertEqual(self.git("branch", "--show-current", cwd=self.destination), "cargo-liner-destination")
        self.assertEqual(staff.by_id(row.id), replace(row,
            worktree=staff.PresentWorktree(remote.local_machine(), self.destination)))

    def assert_recovery(self, step: str) -> None:
        from contextlib import ExitStack
        from scripts.production import unit_move as moving
        from scripts.agents import shutdown

        class InterruptedMove(BaseException):
            pass

        backend = FolderSessionFixture(self.owner, live=True)
        real_git = moving.git
        real_relocate = moving.relocate_linked_checkout
        recipients = [str(self.owner.id)]
        if step in {"deferred", "worker"}:
            recipients.append(str(fixture_worker("idle", self.owner.id).id))
        line = f"{self.new_name}: the folder moved while its session runs; when it is idle, run agents restart --all --only {self.owner.id}"
        real_publish = staff.set_worktree
        real_prepare = shutdown.rename_prepare_notice
        real_notify = shutdown.rename_notify_unit

        def git(checkout: Path, *arguments: str) -> str:
            if arguments[:2] == ("branch", "-m"):
                self.assertTrue(backend.live)
            value = real_git(checkout, *arguments)
            if step == "branch" and arguments[:2] == ("branch", "-m"):
                raise InterruptedMove()
            return value

        def relocate(checkout: Path, destination: Path, identity: worktrees.FolderIdentity) -> Path:
            moved = real_relocate(checkout, destination, identity)
            if step in {"notice error", "notice write"}:
                raise OSError("fixture move failure")
            if step in {"move", "deferred", "stopped", "restarted", "worker", "incomplete"}:
                raise InterruptedMove()
            return moved

        def publish(identity: staff.StaffId, value: staff.PresentWorktree | staff.RemovedWorktree, *,
                    expected: staff.PresentWorktree | staff.RemovedWorktree | staff.WorktreeUnfilled) -> staff.StaffRow:
            result = real_publish(identity, value, expected=expected)
            if step in {"publish", "recreated"}:
                raise InterruptedMove()
            return result

        def prepare(row: staff.StaffRow, name: str) -> None:
            real_prepare(row, name)
            if step == "request":
                raise InterruptedMove()

        def notify(row: staff.StaffRow) -> bool:
            if step == "notice error":
                raise OSError("fixture notice failure")
            result = real_notify(row)
            if step == "notices":
                raise InterruptedMove()
            return result

        attempts: list[tuple[str, str, str]] = []

        def deliver(recipient: str, key: str, text: str) -> None:
            attempts.append((recipient, key, text))
            if step == "move" and len(attempts) == 1:
                raise OSError("fixture delivery failed")

        with (backend.installed(), mock.patch.object(shutdown, "rename_repair_displays", return_value=False),
              mock.patch.object(shutdown, "rename_send_notice", side_effect=deliver)):
            with ExitStack() as interruptions:
                _ = interruptions.enter_context(mock.patch.object(moving, "git", side_effect=git))
                _ = interruptions.enter_context(mock.patch.object(moving, "relocate_linked_checkout", side_effect=relocate))
                _ = interruptions.enter_context(mock.patch.object(staff, "set_worktree", side_effect=publish))
                _ = interruptions.enter_context(mock.patch.object(shutdown, "rename_prepare_notice", side_effect=prepare))
                _ = interruptions.enter_context(mock.patch.object(shutdown, "rename_notify_unit", side_effect=notify))
                if step in {"unknown", "push"}:
                    if step == "unknown":
                        def observe(rows: Iterable[staff.StaffRow], _record: staff.StaffSnapshot) -> list[staff.StaffRow]:
                            return list(rows) if self.source.exists() else []

                        _ = interruptions.enter_context(mock.patch.object(restart, "live_members", side_effect=observe))
                        _ = interruptions.enter_context(mock.patch.object(
                            herdr, "read_conversation", return_value=herdr.UnknownConversation("unreadable")))
                    else:
                        _ = interruptions.enter_context(mock.patch.object(
                            moving, "_push_moved_branch", side_effect=OSError("fixture push failed")))
                    result = self.command()
                    if step == "push":
                        self.assertIn("fixture push failed", result.stderr)
                        self.assertNotEqual(result.returncode, 0)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.splitlines().count(line), 1, result.stdout)
                    self.assertEqual(len(attempts), 1)
                    self.assertIn(str(self.destination), attempts[0][2])
                    self.assertIn("Do not create the old folder again.", attempts[0][2])
                    self.assertIn("Continue your work in the new folder.", attempts[0][2])
                    self.assertIn(f"Only the director needs a restart, one time. Run agents restart --all --only {self.owner.id} to restart it.", attempts[0][2])
                    self.assertIn("If the director's session already started in the new folder, the restart is complete: ask for no restart.", attempts[0][2])
                    self.assertIn("The agent that ran the rename runs it while the director is idle.", attempts[0][2])
                    self.assertIn("No member restarts its own session.", attempts[0][2])
                    self.assertIn("the director asks its showrunner to run that command.", attempts[0][2])
                    return
                if step == "notice write":
                    save = moving.write_json

                    def write(path: Path, value: object) -> None:
                        if path == moving.rename_notice_path(self.owner.id) and "moved_text" in moving.json_object(value):
                            raise OSError("fixture notice write failed")
                        save(path, value)

                    _ = interruptions.enter_context(mock.patch.object(moving, "write_json", side_effect=write))
                    failed = self.command()
                    self.assertEqual(failed.returncode, 1)
                    self.assertEqual(failed.stdout.splitlines().count(line), 1)
                    self.assertIn("rename: fixture move failure", failed.stderr)
                    self.assertEqual(failed.stderr.splitlines().count("anomaly: rename notice: fixture notice write failed"), 1)
                    return
                if step == "notice error":
                    failed = self.command()
                    self.assertEqual(failed.returncode, 1)
                    self.assertIn("rename: fixture move failure", failed.stderr)
                    self.assertIn("anomaly: rename notice: fixture notice failure", failed.stderr)
                    return
                with self.assertRaises(InterruptedMove):
                    _ = self.command()
            if step in {"stopped", "restarted", "worker", "incomplete"}:
                backend.live = step in {"restarted", "worker"}
                session = (herdr.LiveConversation("claude", (998041,)) if backend.live else
                           herdr.UnknownConversation("incomplete") if step == "incomplete" else herdr.StoppedConversation())
                start = worktree_links.SessionStart(str(self.owner.current_session), 998041, (self.destination,))
                with (mock.patch.object(herdr, "read_conversation", return_value=session),
                      mock.patch.object(worktree_links, "live_session_starts",
                                        return_value=worktree_links.SessionStarts((start,), ()))):
                    result = self.command()
                self.assertEqual(result.returncode, 0, result.stderr)
                if step == "worker":
                    self.assertNotIn(line, result.stdout)
                    self.assertEqual([recipient for recipient, _, _ in attempts], recipients[1:])
                else:
                    self.assertEqual(result.stdout.count("agents restart "), int(step == "incomplete"))
                    self.assertEqual(len(attempts), int(step == "incomplete"))
                if step == "incomplete":
                    self.assertEqual(result.stdout.splitlines().count(line), 1)
                if step in {"worker", "incomplete"}:
                    self.assertIn(str(self.source), attempts[0][2])
                    self.assertIn(str(self.destination), attempts[0][2])
                return
            if step == "move":
                self.assertEqual(attempts, [])
            if step == "deferred":
                with mock.patch.object(moving, "worktree_busy", return_value=True):
                    deferred = self.command()
                self.assertEqual(deferred.returncode, 0, deferred.stderr)
                self.assertIn("folder and branch kept", deferred.stdout)
                self.assertEqual(len(attempts), len(recipients))
            if step == "recreated":
                self.source.mkdir()
                _ = (self.source / "session.log").write_text("director output")
            result = self.command()
            if step in {"deferred", "recreated"}:
                self.assertCountEqual([recipient for recipient, _, _ in attempts], recipients)
                for _, _, text in attempts:
                    self.assertIn(str(self.source), text)
                    self.assertIn(str(self.destination), text)
                    self.assertIn("restart", text)
                    self.assertNotIn("Continue the current work", text)
                self.assertIn(f"agents restart --all --only {self.owner.id}", result.stdout)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIsNone(moving.pending_rename(self.owner.id))
                if step == "recreated":
                    self.assertEqual((self.source / "session.log").read_text(), "director output")
                return
            if step == "move":
                line = f"{self.new_name}: the folder moved while its session runs; when it is idle, run agents restart --all --only {self.owner.id}"
                self.assertEqual(result.stdout.splitlines().count(line), 1)
                self.assertEqual(len(attempts), 1)
                first = attempts[0]
                self.assertIn(str(self.destination), first[2])
                retry = self.command()
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertNotIn("agents restart", retry.stdout)
                self.assertEqual(attempts, [first, first])
            self.assertEqual(result.returncode, 0, result.stderr)
            # Nate: "i don't want links at the old path".
            self.assertFalse(os.path.lexists(self.source))
            self.assertEqual(self.git("branch", "--show-current", cwd=self.destination), "destination")
            self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name="destination", former_names=(self.owner.name,),
                worktree=staff.PresentWorktree(remote.local_machine(), self.destination)))
            self.assertEqual((backend.starts, backend.stops), ([], []))
            self.assertTrue(backend.live)
            before = file_versions(self.root)
            starts, stops = backend.starts.copy(), backend.stops.copy()
            rerun = self.command()
            self.assertEqual((rerun.returncode, rerun.stdout, rerun.stderr), (0, "unchanged\n", ""))
            self.assertEqual(file_versions(self.root), before)
            self.assertEqual((backend.starts, backend.stops), (starts, stops))

    def test_deferred_custom_branch_rename_refuses_a_second_rename(self) -> None:
        from scripts.agents import shutdown

        for origin in ("normal", "absent", "no push", "legacy absent"):
            with self.subTest(origin=origin), saved_fixture(self.root) as restore, ExitStack() as scope:
                _ = scope.callback(restore)
                delivered: dict[tuple[str, str], str] = {}

                def deliver(recipient: str, key: str, text: str) -> None:
                    _ = delivered.setdefault((recipient, key), text)

                _ = scope.enter_context(mock.patch.object(shutdown, "rename_send_notice", side_effect=deliver))
                pushes: list[tuple[str, ...]] = []
                if origin in {"absent", "legacy absent"}:
                    _ = self.git("remote", "remove", "origin")
                if origin == "no push":
                    git = unit_move.git

                    def refuse_push(checkout: Path, *arguments: str) -> str:
                        if arguments[:1] == ("push",):
                            pushes.append(arguments)
                            raise OSError("This branch must stay local.")
                        return git(checkout, *arguments)

                    _ = scope.enter_context(mock.patch.object(unit_move, "git", side_effect=refuse_push))
                _ = self.git("branch", "-m", "feature", cwd=self.source)
                destination = self.source.with_name("cargo-liner-omega")
                backend = FolderSessionFixture(self.owner, live=True)
                with (backend.installed(), mock.patch.object(shutdown, "rename_repair_displays", return_value=False),
                      mock.patch.object(unit_move, "worktree_busy", side_effect=[True, False, False])):
                    arguments = ["rename", str(self.owner.id), self.new_name, "--to-branch", "feature"]
                    result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                        dict(os.environ), self.checkout)
                    self.assertEqual((result.returncode, result.stderr), (0, ""))
                    self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name=self.new_name, former_names=(self.owner.name,)))
                    self.assertEqual(unit_move.pending_rename(self.owner.id), unit_move.PendingRename(
                        self.source, self.destination, "feature", "feature", self.new_name))
                    movement = unit_move.json_object(unit_move.read_json(unit_move.rename_move_path(self.owner.id)))
                    self.assertIs(movement["branch_change"], False)
                    if origin == "legacy absent":
                        del movement["branch_change"]
                        unit_move.write_json(unit_move.rename_move_path(self.owner.id), movement)
                    fields = unit_move.json_object(unit_move.read_json(shutdown.rename_notice_path(self.owner.id)))
                    self.assertEqual(set(fields), {"key", "pending"})
                    self.assertEqual(list(delivered.values()),
                                     [f"The unit director is now named {self.new_name}. Continue the current work."])
                    self.assertTrue(self.source.is_dir())
                    other = ["rename", str(self.owner.id), "omega", "--to-branch", "feature"]
                    _ = self.git("worktree", "lock", "--reason", f"staff:{self.owner.id}", str(self.source))
                    before = file_versions(self.root)
                    refused = invoke_cli(shutdown, lambda: shutdown.main(other), other, dict(os.environ), self.checkout)
                    self.assertEqual(refused.returncode, 1)
                    self.assertIn(f"pending rename to {self.new_name}", refused.stderr)
                    self.assertEqual(file_versions(self.root), before)
                    _ = self.git("worktree", "unlock", str(self.source))
                    result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                        dict(os.environ), self.checkout)
                    self.assertEqual((result.returncode, result.stderr), (0, ""))
                    self.assertEqual(result.stdout.splitlines()[-1], "done")
                    self.assertEqual([recipient for recipient, _ in delivered], [str(self.owner.id)] * 2)
                    message = list(delivered.values())[1]
                    self.assertIn(str(self.source), message)
                    self.assertIn(str(self.destination), message)
                    self.assertNotIn("Continue the current work", message)
                    result = invoke_cli(shutdown, lambda: shutdown.main(other), other, dict(os.environ), self.checkout)
                    self.assertEqual((result.returncode, result.stderr), (0, ""))
                    self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name="omega", former_names=(self.owner.name, self.new_name),
                        worktree=staff.PresentWorktree(remote.local_machine(), destination)))
                    self.assertEqual(self.git("branch", "--show-current", cwd=destination), "feature")
                    self.assertFalse(shutdown.rename_notice_path(self.owner.id).exists())
                    self.assertIsNone(unit_move.pending_rename(self.owner.id))
                    self.assertEqual((backend.starts, backend.stops), ([], []))
                    self.assertTrue(backend.live)
                self.assertEqual(pushes, [])

    def test_immediate_staff_rename_recovers_each_git_stage(self) -> None:
        cases = ((self.old_name, self.new_name, False), ("alpha", "beta-alpha", False),
                 ("alpha", "beta-alpha", True), ("alpha-beta", "beta", False),
                 ("alpha-beta", "beta", True), ("liner-alpha", "alpha", False))
        with saved_fixture(self.root) as restore:
            for old_name, new_name, custom_branch in cases:
                with ExitStack() as case:
                    _ = case.callback(restore)
                    self.assert_immediate_rename_stages(old_name, new_name, custom_branch)

    def assert_immediate_rename_stages(self, old_name: str, new_name: str, custom_branch: bool) -> None:
        from scripts.agents import shutdown

        owner = self.owner
        source = self.source
        destination = self.destination
        target_branch = "cargo-liner-destination"
        if old_name != self.old_name:
            source = self.source.with_name(f"cargo-liner-{old_name}")
            destination = source.with_name(f"cargo-liner-{new_name}")
            _ = self.git("worktree", "move", str(self.source), str(source))
            owner = staff.set_worktree(owner.id, staff.PresentWorktree(remote.local_machine(), source),
                                      expected=owner.worktree)
            owner = staff.rename(owner.id, old_name)
            _ = self.git("branch", "-m", "feature" if custom_branch else f"demo-{old_name}", cwd=source)
            target_branch = "feature" if custom_branch else f"demo-{new_name}"
        _ = unit_move.prepare_rename(owner, destination, target_branch, new_name)
        shutdown.rename_prepare_notice(owner, new_name)
        renamed = staff.rename(owner.id, new_name)
        stages = ["staff", "move", "branch", "publication", "cleanup"]
        if old_name == "alpha" and new_name == "beta-alpha" and not custom_branch:
            stages.append("new rename")
        with saved_fixture(self.root) as restore:
            for stage in stages:
                with (self.subTest(old=old_name, new=new_name, custom=custom_branch, stage=stage),
                      ExitStack() as recovery):
                    _ = recovery.callback(restore)
                    if stage != "staff":
                        _ = self.git("worktree", "lock", "--reason", f"staff:{owner.id}", str(source))
                        _ = self.git("worktree", "move", "--force", "--force", str(source), str(destination))
                    if stage in {"branch", "publication", "cleanup"} and not custom_branch:
                        _ = self.git("branch", "-m", target_branch, cwd=destination)
                    if stage in {"publication", "cleanup"}:
                        _ = staff.set_worktree(renamed.id, staff.PresentWorktree(remote.local_machine(), destination),
                                               expected=renamed.worktree)
                    if stage == "cleanup":
                        _ = self.git("worktree", "unlock", str(destination))
                        _ = shutdown.rename_notify_unit(renamed)
                    backend = FolderSessionFixture(renamed, live=True)
                    arguments = ["rename", str(owner.id), new_name]
                    with (backend.installed(), mock.patch.object(shutdown, "rename_repair_displays", return_value=False),
                          mock.patch.object(unit_move, "move_idle_folder", wraps=unit_move.move_idle_folder) as move):
                        if stage == "new rename":
                            before = file_versions(self.root)
                            other = ["rename", str(owner.id), "gamma"]
                            refused = invoke_cli(shutdown, lambda: shutdown.main(other), other,
                                                 dict(os.environ), self.checkout)
                            self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                            self.assertIn("pending rename to beta-alpha", refused.stderr)
                            self.assertEqual(file_versions(self.root), before)
                            self.assertEqual(staff.by_id(renamed.id), renamed)
                            self.assertEqual(self.git("branch", "--show-current", cwd=destination), "demo-alpha")
                            move.assert_not_called()
                            other_move = ["move-folder", "--unit", str(owner.id), "--to", str(source.with_name("elsewhere"))]
                            refused = invoke_cli(unit_move, lambda: unit_move.main(other_move), other_move,
                                                 dict(os.environ), self.checkout)
                            self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                            self.assertIn("pending rename to beta-alpha", refused.stderr)
                            self.assertEqual(file_versions(self.root), before)
                        result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                            dict(os.environ), self.checkout)
                        self.assertEqual((result.returncode, result.stderr), (0, ""))
                        self.assertEqual(staff.by_id(renamed.id), replace(renamed,
                            worktree=staff.PresentWorktree(remote.local_machine(), destination)))
                        self.assertEqual(self.git("branch", "--show-current", cwd=destination), target_branch)
                        self.assertFalse(unit_move.move_locked(renamed.id, destination))
                        self.assertFalse(shutdown.rename_notice_path(renamed.id).exists())
                        self.assertIsNone(unit_move.pending_rename(renamed.id))
                        self.assertEqual((backend.starts, backend.stops), ([], []))
                        self.assertTrue(backend.live)
                        if stage == "cleanup":
                            move.assert_not_called()
                            self.assertIn(result.stdout.strip(), {"unchanged", "done"})
                        before = file_versions(self.root)
                        rerun = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                           dict(os.environ), self.checkout)
                        self.assertEqual((rerun.returncode, rerun.stdout, rerun.stderr), (0, "unchanged\n", ""))
                        self.assertEqual(file_versions(self.root), before)

    def test_rename_recovers_the_branch_at_the_current_staff_path(self) -> None:
        from scripts.agents import shutdown

        for target in ("requested", "replacement", "completed"):
            with self.subTest(target=target), saved_fixture(self.root) as restore, ExitStack() as scope:
                _ = scope.callback(restore)
                pending = unit_move.prepare_rename(self.owner, self.source, "requested", self.owner.name)
                _ = self.git("worktree", "move", str(self.source), str(self.destination))
                row = staff.set_worktree(self.owner.id, staff.PresentWorktree(remote.local_machine(), self.destination),
                                         expected=self.owner.worktree)
                if target == "completed":
                    _ = self.git("branch", "-m", pending.branch, cwd=self.destination)
                branch = pending.branch if target == "completed" else target
                plan = shutdown.rename_plan(str(row.id), row.name, to_branch=branch)
                self.assertEqual(unit_move.pending_rename(row.id), pending)
                backend = FolderSessionFixture(row, live=False)
                with backend.installed(), mock.patch.object(shutdown, "rename_repair_displays", return_value=False):
                    _ = shutdown.rename_apply_unit(plan)
                self.assertIsNone(unit_move.pending_rename(row.id))
                self.assertEqual(unit_move.checked_out_branch(self.destination), branch)
                self.assertFalse(self.source.exists())

    def test_pending_rename_refuses_an_unrecorded_path_or_branch(self) -> None:
        from scripts.agents import shutdown

        for changed in ("folder", "branch"):
            with self.subTest(changed=changed), saved_fixture(self.root) as restore, ExitStack() as scope:
                _ = scope.callback(restore)
                pending = unit_move.prepare_rename(self.owner, self.destination, "cargo-liner-destination", self.new_name)
                renamed = staff.rename(self.owner.id, self.new_name)
                if changed == "folder":
                    found = self.source.with_name("cargo-liner-unexpected")
                    _ = self.git("worktree", "lock", "--reason", f"staff:{renamed.id}", str(self.source))
                    _ = self.git("worktree", "move", "--force", "--force", str(self.source), str(found))
                    wanted = str(found)
                else:
                    wanted = "unexpected-source"
                    _ = self.git("branch", "-m", wanted, cwd=self.source)
                backend = FolderSessionFixture(renamed, live=True)
                before = file_versions(self.root)
                arguments = ["rename", str(renamed.id), self.new_name]
                with backend.installed(), mock.patch.object(shutdown, "rename_repair_displays") as displays:
                    result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                        dict(os.environ), self.checkout)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(wanted, result.stderr)
                self.assertIn(f"pending rename to {self.new_name}", result.stderr)
                self.assertEqual(file_versions(self.root), before)
                self.assertEqual(unit_move.pending_rename(renamed.id), pending)
                self.assertEqual(staff.by_id(renamed.id), renamed)
                self.assertEqual((backend.starts, backend.stops), ([], []))
                displays.assert_not_called()

    def test_pending_rename_refuses_a_different_branch_before_worker_migration(self) -> None:
        from scripts.agents import shutdown

        pending = unit_move.prepare_rename(self.owner, self.destination, "cargo-liner-destination", self.new_name)
        renamed = staff.rename(self.owner.id, self.new_name)
        _ = self.git("worktree", "lock", "--reason", f"staff:{renamed.id}", str(self.source))
        arguments = ["rename", str(renamed.id), self.new_name, "--to-branch", "another-branch"]
        before = file_versions(self.root)
        with mock.patch.object(shutdown, "rename_qualified_workers") as migration:
            result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                dict(os.environ), self.checkout)
            self.assertEqual((result.returncode, result.stdout, result.stderr),
                             (1, "", f"rename: {renamed.name}: finish the pending rename to {pending.name}\n"))
            request = shutdown.RenamePlan(renamed, self.new_name,
                                          shutdown.UnitBranchMove(pending.source_branch, "another-branch"))
            with self.assertRaisesRegex(unit_move.RenameRefused, f"finish the pending rename to {pending.name}"):
                _ = shutdown.rename_apply_unit(request)
        migration.assert_not_called()
        self.assertEqual(unit_move.pending_rename(renamed.id), pending)
        self.assertEqual(staff.by_id(renamed.id), renamed)
        self.assertEqual(file_versions(self.root), before)

    def test_completed_rename_clears_for_an_unrecorded_detached_checkout(self) -> None:
        _ = self.git("switch", "--detach", cwd=self.source)
        with mock.patch.dict(os.environ, {"WORKTREES_STATE_DIR": str(self.root / "worktree-state")}):
            pending = unit_move.prepare_rename(self.owner, self.destination, unit_move.KeepBranch.CURRENT, self.new_name)
            renamed = staff.rename(self.owner.id, self.new_name)
            _ = self.git("worktree", "move", str(self.source), str(self.destination))
            moved = staff.set_worktree(renamed.id, staff.PresentWorktree(remote.local_machine(), self.destination),
                                       expected=renamed.worktree)

            self.assertTrue(unit_move.finish_rename(moved, pending))
            self.assertIsNone(unit_move.pending_rename(moved.id))
            self.assertIsNone(worktrees.checkout_record(self.destination))
            self.assertEqual(self.git("branch", "--show-current", cwd=self.destination), "")

    def test_completed_rename_clears_after_the_checkout_is_removed(self) -> None:
        from scripts.agents import shutdown

        target_branch = "cargo-liner-destination"
        _ = unit_move.prepare_rename(self.owner, self.destination, target_branch, self.new_name)
        renamed = staff.rename(self.owner.id, self.new_name)
        _ = self.git("worktree", "move", str(self.source), str(self.destination))
        _ = self.git("branch", "-m", target_branch, cwd=self.destination)
        removed = staff.set_worktree(renamed.id, staff.RemovedWorktree(
            remote.local_machine(), self.destination, staff.ParkedBranch(target_branch)), expected=renamed.worktree)
        _ = self.git("worktree", "remove", str(self.destination))
        _ = self.git("switch", "--detach")
        owner_record = worktrees.new_record(self.checkout, "main", self.checkout, self.git("rev-parse", "HEAD"), "", "")
        arguments = ["rename", str(removed.id), self.new_name]
        with (mock.patch.dict(os.environ, {"WORKTREES_STATE_DIR": str(self.root / "worktree-state")}),
              mock.patch.object(shutdown, "rename_repair_displays", return_value=False),
              mock.patch.object(unit_move, "move_idle_folder", wraps=unit_move.move_idle_folder) as move):
            worktrees.write_record(owner_record)
            result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                dict(os.environ), self.checkout)
            self.assertEqual(worktrees.checkout_record(self.checkout), owner_record)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "done\n", ""))
        self.assertEqual(staff.by_id(removed.id), removed)
        self.assertIsNone(unit_move.pending_rename(removed.id))
        self.assertFalse(self.destination.exists())
        self.assertEqual(self.git("--git-dir", str(self.root / "origin.git"), "for-each-ref",
                                  "--format=%(objectname)", f"refs/heads/{target_branch}"),
                         self.git("rev-parse", f"refs/heads/{target_branch}"))
        move.assert_not_called()

    def test_failed_push_recovers_after_the_checkout_is_removed(self) -> None:
        from scripts.agents import shutdown

        target_branch = "destination"
        for removed_location in (False, True):
            with self.subTest(removed=removed_location), saved_fixture(self.root) as restore, ExitStack() as scope:
                _ = scope.callback(restore)
                owner = self.owner
                if removed_location:
                    owner = staff.set_worktree(owner.id, staff.RemovedWorktree(
                        remote.local_machine(), self.source, staff.ParkedBranch("cargo-liner-source")),
                        expected=owner.worktree)
                backend = FolderSessionFixture(owner, live=False)
                _ = scope.enter_context(backend.installed())
                _ = scope.enter_context(mock.patch.object(shutdown, "rename_repair_displays", return_value=False))
                git = unit_move.git

                def failed_push(checkout: Path, *arguments: str) -> str:
                    if arguments[:1] == ("push",):
                        raise OSError("The push stopped.")
                    return git(checkout, *arguments)

                with mock.patch.object(unit_move, "git", side_effect=failed_push):
                    failed = self.command()
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn("The push stopped.", failed.stderr)
                pending = unit_move.pending_rename(owner.id)
                self.assertIsNotNone(pending)
                assert pending is not None
                self.assertTrue(pending.branch_change)
                current = staff.by_id(owner.id)
                assert current is not None
                self.assertEqual(current.worktree.path if not isinstance(current.worktree, staff.WorktreeUnfilled) else None,
                                 self.destination)
                if removed_location:
                    self.assertEqual(current.worktree, staff.RemovedWorktree(
                        remote.local_machine(), self.destination, staff.ParkedBranch("cargo-liner-source")))
                self.assertIn(target_branch, failed.stderr)
                self.assertEqual(len(failed.stderr.splitlines()), 1, failed.stderr)
                tip = self.git("rev-parse", f"refs/heads/{target_branch}")
                if not removed_location:
                    current = staff.set_worktree(current.id, staff.RemovedWorktree(
                        remote.local_machine(), self.destination, staff.ParkedBranch(target_branch)),
                        expected=current.worktree)
                _ = self.git("worktree", "remove", "--force", "--force", str(self.destination))
                arguments = ["rename", str(current.id), self.new_name]
                with mock.patch.object(unit_move, "git", side_effect=failed_push):
                    refused = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                         dict(os.environ), self.checkout)
                self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                self.assertEqual(len(refused.stderr.splitlines()), 1, refused.stderr)
                self.assertIn(target_branch, refused.stderr)
                self.assertEqual(unit_move.pending_rename(current.id), pending)
                self.assertEqual(staff.by_id(current.id), current)
                result = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                    dict(os.environ), self.checkout)
                expected_error = f"anomaly: folder is absent: {self.destination}\n" if removed_location else ""
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "done\n", expected_error))
                self.assertEqual(self.git("--git-dir", str(self.root / "origin.git"), "rev-parse",
                                          f"refs/heads/{target_branch}"), tip)
                self.assertIsNone(unit_move.pending_rename(current.id))
                self.assertEqual(staff.by_id(current.id), replace(current, worktree=staff.RemovedWorktree(
                    remote.local_machine(), self.destination, staff.ParkedBranch(target_branch))))
                self.assertFalse(self.destination.exists())
                self.assertEqual((backend.starts, backend.stops), ([], []))
                before = file_versions(self.root)
                retry = invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments,
                                   dict(os.environ), self.checkout)
                self.assertEqual((retry.returncode, retry.stdout, retry.stderr), (0, "unchanged\n", ""))
                self.assertEqual(file_versions(self.root), before)

    def test_missing_checkout_requires_a_matching_removed_location(self) -> None:
        pending = unit_move.prepare_rename(self.owner, self.destination, "cargo-liner-destination", self.new_name)
        _ = self.git("worktree", "remove", str(self.source))
        states = (staff.PresentWorktree(remote.local_machine(), self.destination), staff.WorktreeUnfilled(),
                  staff.RemovedWorktree(remote.local_machine(), self.destination, staff.BranchUnrecorded()),
                  staff.RemovedWorktree(remote.local_machine(), self.destination, staff.ParkedBranch("unexpected")))
        for location in states:
            with self.subTest(location=location):
                row = replace(self.owner, worktree=location)
                with self.assertRaises(unit_move.RenameRefused):
                    _ = unit_move.finish_rename(row, pending)
                self.assertEqual(unit_move.pending_rename(row.id), pending)
        row = replace(self.owner, worktree=staff.RemovedWorktree(
            remote.local_machine(), self.destination, staff.ParkedBranch(pending.source_branch)))
        self.assertFalse(unit_move.finish_rename(row, pending))
        self.assertEqual(unit_move.pending_rename(row.id), pending)

    def test_rerun_finishes_after_the_move_request(self) -> None:
        self.assert_recovery("request")

    def test_rerun_finishes_after_move(self) -> None:
        with saved_fixture(self.root) as restore:
            for step in ("move", "deferred", "notice error", "notice write", "unknown", "push",
                         "stopped", "restarted", "worker", "incomplete"):
                with self.subTest(step=step):
                    restore()
                    self.assert_recovery(step)

    def test_rerun_finishes_after_publish(self) -> None:
        with saved_fixture(self.root) as restore:
            for step in ("publish", "recreated"):
                with self.subTest(step=step):
                    restore()
                    self.assert_recovery(step)

    def test_rerun_finishes_after_branch(self) -> None:
        self.assert_recovery("branch")

    def test_rerun_finishes_after_the_notices(self) -> None:
        self.assert_recovery("notices")

    def test_both_native_families_keep_current_session_without_a_launch_record(self) -> None:
        from scripts.agents import shutdown

        for kind in ("claude", "codex"):
            with self.subTest(kind=kind), saved_fixture(self.root) as restore:
                self.transcript(kind)
                self.assertEqual(list(self.records.iterdir()), [])
                backend = FolderSessionFixture(self.owner, live=True)
                with backend.installed(), mock.patch.object(shutdown, "rename_repair_displays", return_value=False):
                    result = self.command()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((backend.resumes, backend.stops, backend.starts), ([], [], []))
                self.assertTrue(backend.live)
                self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name="destination", former_names=(self.owner.name,),
                    worktree=staff.PresentWorktree(remote.local_machine(), self.destination)))
                self.assertEqual(list(self.records.iterdir()), [])
                restore()

    def test_dirty_work_does_not_refuse_a_nondestructive_move(self) -> None:
        from scripts.agents import shutdown

        with saved_fixture(self.root) as restore:
            for state in ("idle", "live detached run", "stale detached record", "snapshot copy", "shell"):
                with self.subTest(state=state), ExitStack() as scope:
                    restore()
                    _ = (self.source / "kept.txt").write_text("Keep the uncommitted edit.\n")
                    _ = (self.source / "draft.md").write_text("Keep the untracked draft.\n")
                    tip = self.git("rev-parse", "HEAD", cwd=self.source)
                    commands: list[subprocess.Popen[bytes]] = []
                    if state in {"live detached run", "stale detached record"}:
                        run = self.root / "run"
                        records = run / "detached_runs"
                        records.mkdir(parents=True)
                        _ = (run / "progress_history_state.json").write_text(json.dumps({"owner_staff_id": self.owner.id}))
                        _ = staff.set_run(self.owner.id, staff.OpenRun(run))
                        path = records / "gate.json"
                        script = run / "detached_runs.py"
                        _ = script.write_text("import sys\nsys.stdin.buffer.read()\n")
                        process = subprocess.Popen([sys.executable, str(script), "supervise", str(path)],
                            cwd=self.checkout, stdin=subprocess.PIPE)
                        _ = scope.callback(process.communicate, timeout=TEST_HANG_GUARD_SECS)
                        commands.append(process)
                        _ = path.write_text(json.dumps({"status": "running", "pid": process.pid}))
                        if state == "stale detached record":
                            _ = process.communicate(timeout=TEST_HANG_GUARD_SECS)
                    if state in {"snapshot copy", "shell"}:
                        argv = ([sys.executable, "copies.py", "run", "--repo", str(self.source), "--", "true"]
                                if state == "snapshot copy" else ["sh"])
                        fake_unit_host.process(self.env, 998201, 1, argv, {}, cwd=self.source)
                    backend = FolderSessionFixture(self.owner, live=True)
                    with backend.installed(), mock.patch.object(shutdown, "rename_repair_displays", return_value=False):
                        result = self.command()
                        self.assertEqual(result.returncode, 0, result.stderr)
                        if state == "live detached run":
                            self.assertIn("folder and branch kept", result.stdout)
                            self.assertIsNone(commands[0].poll())
                            self.assertEqual(self.git("branch", "--show-current", cwd=self.source), "cargo-liner-source")
                            self.assertEqual((backend.starts, backend.stops), ([], []))
                            _ = commands[0].communicate(timeout=TEST_HANG_GUARD_SECS)
                            self.assertEqual(self.command().returncode, 0)
                        if state in {"snapshot copy", "shell"}:
                            self.assertIn("rerun rename when idle", result.stdout)
                            self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name=self.new_name, former_names=(self.owner.name,)))
                            self.assertEqual(self.git("branch", "--show-current", cwd=self.source), "cargo-liner-source")
                            self.assertFalse(self.destination.exists())
                            self.assertEqual((backend.starts, backend.stops), ([], []))
                            shutil.rmtree(Path(self.env["HERDR_PROC"]) / "998201")
                            retried = self.command()
                            self.assertEqual(retried.returncode, 0, retried.stderr)
                            self.assertNotIn("rerun rename when idle", retried.stdout)
                    self.assertEqual((self.destination / "kept.txt").read_text(), "Keep the uncommitted edit.\n")
                    self.assertEqual((self.destination / "draft.md").read_text(), "Keep the untracked draft.\n")
                    self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.destination), tip)
                    self.assertEqual((backend.starts, backend.stops), ([], []))
                    self.assertTrue(backend.live)

    def test_rename_moves_the_worktree_with_released_running_and_waiting_runs(self) -> None:
        from scripts.agents import shutdown
        from scripts.build_queue import admission_wire
        from scripts.build_queue.admission_test_support import AdmissionFixture, only_admitted
        from scripts.build_queue.test_place_take import run_since, unit_request, wait_in_line

        run = self.root / "run"
        records = run / "detached_runs"
        records.mkdir(parents=True)
        _ = (run / "progress_history_state.json").write_text(json.dumps({"owner_staff_id": self.owner.id}))
        _ = staff.set_run(self.owner.id, staff.OpenRun(run))
        script = run / "detached_runs.py"
        _ = script.write_text("import sys\nsys.stdin.buffer.read()\n")
        backend = FolderSessionFixture(self.owner, live=True)
        tip = self.git("rev-parse", "HEAD", cwd=self.source)
        queue_root = self.root / "admission"
        queue_root.mkdir()
        rename_environment = dict(os.environ)
        with ExitStack() as scope, AdmissionFixture(root=queue_root) as queue:
            running_id = queue.run_owner()
            running = unit_request(queue, running_id, unit=self.old_name)
            grant = only_admitted(queue.server.handle_request(running))
            queue.clock.advance(5)
            waiting_id = queue.run_owner()
            waiting = unit_request(queue, waiting_id, unit=self.old_name)
            wait_in_line(queue, waiting)
            self.assertEqual(queue.queue_pids(), [waiting.owner.pid])
            waiting_since = run_since(queue, waiting_id)
            saved: dict[Path, bytes] = {}
            supervisors: list[subprocess.Popen[bytes]] = []
            for label, identity in (("running gate", running_id), ("waiting gate", waiting_id)):
                path = records / f"{label.replace(' ', '-')}.json"
                supervisor = subprocess.Popen([sys.executable, str(script), "supervise", str(path)],
                    cwd=self.checkout, stdin=subprocess.PIPE)
                _ = scope.callback(supervisor.communicate, timeout=TEST_HANG_GUARD_SECS)
                supervisors.append(supervisor)
                _ = path.write_text(json.dumps({
                    "status": "running", "pid": supervisor.pid, "label": label, "cwd": str(self.source),
                    "command": [sys.executable, "copies.py", "run", "--repo", str(self.source), "--commit", tip],
                    "staff_id": self.owner.id, "command_pid": identity.pid,
                    "command_started": identity.start_time, "copies_source_released": True,
                }))
                saved[path] = path.read_bytes()
            with (backend.installed(), mock.patch.object(shutdown, "rename_repair_displays", return_value=False),
                  mock.patch.dict(os.environ, rename_environment, clear=True)):
                result = self.command()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("rerun rename when idle", result.stdout)
                row = staff.by_id(self.owner.id)
                assert row is not None
                self.assertEqual((row.name, row.worktree, row.run),
                                 (self.new_name, staff.PresentWorktree(remote.local_machine(), self.destination),
                                  staff.OpenRun(run)))
                self.assertFalse(os.path.lexists(self.source))
                self.assertEqual(self.git("branch", "--show-current", cwd=self.destination), self.new_name)
                self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.destination), tip)
                self.assertEqual((backend.starts, backend.stops), ([], []))
                self.assertEqual({path: path.read_bytes() for path in saved}, saved)
                self.assertEqual([child.poll() for child in supervisors], [None, None])
            self.assertEqual(queue.queue_pids(), [waiting.owner.pid])
            self.assertEqual(run_since(queue, waiting_id), waiting_since)
            self.assertEqual(queue.server.handle_request(admission_wire.ReleaseRequest("result", grant.reservation, 0)),
                             [admission_wire.Ok()])

    def test_existing_target_refuses_without_overwriting_any_file(self) -> None:
        from scripts.agents import shutdown

        self.destination.mkdir()
        marker = self.destination / "owned-by-another-unit.txt"
        _ = marker.write_text("Keep this destination.\n")
        before = file_versions(self.destination)
        backend = FolderSessionFixture(self.owner, live=True)
        with backend.installed(), mock.patch.object(shutdown, "rename_repair_displays", return_value=False):
            result = self.command()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(file_versions(self.destination), before)
        self.assertTrue(self.source.is_dir())
        row = staff.by_id(self.owner.id)
        assert row is not None
        self.assertEqual(row.worktree, self.owner.worktree)

    def test_same_row_lock_refuses_without_stopping_or_moving(self) -> None:
        import fcntl
        from scripts.agents import shutdown

        backend = FolderSessionFixture(self.owner, live=True)
        lock = self.staff_file.parent / "rows" / f"{self.owner.id}.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        with (backend.installed(), mock.patch.object(shutdown, "rename_repair_displays", return_value=False),
              lock.open("a") as handle):
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before = file_versions(self.root)
            result = self.command()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((backend.starts, backend.stops), ([], []))
        self.assertEqual(file_versions(self.root), before)
        self.assertTrue(self.source.is_dir())
        self.assertFalse(self.destination.exists())

    def test_stopped_unit_moves_its_row_and_branch_and_stays_stopped(self) -> None:
        from scripts.agents import shutdown

        old_branch = self.git("branch", "--show-current", cwd=self.source)
        old_tip = self.git("rev-parse", "HEAD", cwd=self.source)
        _ = self.git("push", "origin", old_branch)
        backend = FolderSessionFixture(self.owner, live=False)
        with backend.installed(), mock.patch.object(shutdown, "rename_repair_displays", return_value=False):
            result = self.command()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(backend.starts, [])
            self.assertFalse(backend.live)
            self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name="destination", former_names=(self.owner.name,),
                worktree=staff.PresentWorktree(remote.local_machine(), self.destination)))
            self.assertEqual(self.git("branch", "--show-current", cwd=self.destination), "destination")
            self.assertEqual(self.git("ls-remote", "--heads", "origin", old_branch, "destination").splitlines(),
                             [f"{old_tip}\trefs/heads/{old_branch}", f"{old_tip}\trefs/heads/destination"])
            before = file_versions(self.root)
            rerun = self.command()
            self.assertEqual((rerun.returncode, rerun.stdout, rerun.stderr), (0, "unchanged\n", ""))
            self.assertEqual(file_versions(self.root), before)
            self.assertEqual((backend.starts, backend.stops), ([], []))
            self.assertFalse(backend.live)

    def test_rename_keeps_saved_messages_list_assignments_and_queue_dependencies(self) -> None:
        from scripts.agents import shutdown

        keeper = fixture_member("producer", name="morty")
        peer = fixture_member("unit", name="peer", parent=self.owner.parent)
        config = Path(self.env["CONF_DIR"])
        state = self.root / "state"
        with (mock.patch.dict(os.environ, {"SHOWRUNNER_STATE_DIR": str(self.root / "showrunner"),
                                          "UNIT_QUEUE_STATE_DIR": str(self.root / "unit-queues"),
                                          "XDG_STATE_HOME": str(state), "USER_ZONE": "UTC"}),
              mock.patch.object(send, "STATE", state / "message")):
            _ = write_config_fixture(config / "console.conf", f"page.list.owner={keeper.id}\n")
            affected = the_list.add(keeper.id, "Check the result", owner=self.owner.id, source="fixture",
                                    changes={"unit": self.old_name})
            legacy = the_list.add(keeper.id, "Check the legacy assignment", owner=staff.StaffId(self.old_name),
                                  source="fixture", changes={"unit": self.old_name})
            unrelated = the_list.add(keeper.id, "Check the other result", owner=peer.id, source="fixture",
                                     changes={"unit": peer.name})
            for address, body in ((self.old_name, "Monitor the run."), (peer.name, "Keep this message.")):
                send.enqueue(send.Message(address, "fixture", "", body, None), "offline", send.now())
            hold = review_hold.DirectorPauseHold(self.owner.id, "fixture-pause", review_hold.PausedDirector())
            at = send.now().timestamp()
            held = review_hold.PauseHeldMessage.incoming(review_hold.ReviewMessage("fixture", at, "Held while paused."))
            hold.keep((held,), at)
            held_text = hold.path.read_text()
            self.assertIn("Held while paused.", held_text)
            dependencies = ("source/3", "source-extra/3", "abc1234")
            for row, after_values in ((self.owner, dependencies), (peer, dependencies[:1])):
                with (mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": row.current_session}),
                      redirect_stdout(io.StringIO())):
                    for after in after_values:
                        self.assertEqual(unit_queue.main(["add", "--text", "Check the result", "--after", after]), 0)

            backend = FolderSessionFixture(self.owner, live=False)
            with backend.installed(), mock.patch.object(shutdown, "rename_repair_displays", return_value=False):
                renamed = self.command()
                self.assertEqual(renamed.returncode, 0, renamed.stdout + renamed.stderr)
                for item in (affected, legacy):
                    with self.subTest(item=item.id):
                        changed = list_records.load(keeper.id, item.id)
                        self.assertEqual((changed.owner, changed.unit), (self.owner.id, self.new_name))
                self.assertEqual(list_records.load(keeper.id, unrelated.id), unrelated)
                messages = send.read_queue(send.queue_for(self.new_name))
                self.assertEqual([entry["text"] for entry in messages], ["Monitor the run."])
                self.assertIn(messages[0]["to"], (self.new_name, send.staff_queue_key(self.owner.id)))
                self.assertEqual(hold.path.read_text(), held_text)
                self.assertEqual([(entry["to"], entry["text"]) for entry in send.read_queue(send.queue_for(peer.name))],
                                 [(peer.name, "Keep this message.")])
                expected = [
                    unit_queue.QueuedItem("Check the result", after)
                    for after in ("destination/3", "source-extra/3", "abc1234")
                ]
                self.assertEqual(unit_queue.read_items(self.owner.id), expected)
                self.assertEqual(unit_queue.read_items(peer.id), expected[:1])
                repeated = self.command()
                self.assertEqual((repeated.returncode, repeated.stdout, repeated.stderr), (0, "unchanged\n", ""))


class FolderRenameConfigTests(FolderRenameFixture):
    def test_each_git_call_reads_the_changed_command_limit_and_obeys_the_deadline(self) -> None:
        from scripts.agents import worker_lifecycle
        from scripts.lint.memory_test_support import write_config_fixture
        from scripts.production import unit_move as moving

        for configured, remaining, expected in ((37, 100, 37), (11, 100, 11), (11, 4, 4)):
            with self.subTest(configured=configured, remaining=remaining):
                _ = write_config_fixture(self.configuration, f"rename_command_timeout_seconds={configured}\n")
                response = subprocess.CompletedProcess(["git"], 0, "kept\n", "")
                with (mock.patch.object(time, "monotonic", return_value=100),
                      worker_lifecycle.operation_deadline(deadline=100 + remaining),
                      mock.patch.object(subprocess, "run", return_value=response) as command):
                    self.assertEqual(moving.git(self.source, "status", "--porcelain"), "kept")
                self.assertEqual(command.call_args.kwargs["timeout"], expected)

    def test_changed_wait_and_poll_limits_take_effect_at_each_use(self) -> None:
        from scripts.lint.memory_test_support import write_config_fixture
        from scripts.production import unit_move as moving

        wait_for_rows = cast(Callable[..., bool], getattr(moving, "_wait_folder_rows"))
        for running in (False, True):
            for limit, poll in ((3, 1), (2, 0.5)):
                with self.subTest(running=running, limit=limit, poll=poll):
                    key = "rename_live_wait_seconds" if running else "rename_run_stop_wait_seconds"
                    _ = write_config_fixture(self.configuration, f"{key}={limit}\nrename_poll_seconds={poll}\n")
                    clock = [100.0]
                    delays: list[float] = []
                    def sleep(seconds: float) -> None:
                        self.assertGreater(seconds, 0)
                        self.assertLessEqual(seconds, poll)
                        delays.append(seconds)
                        clock[0] += seconds
                    def observe() -> set[staff.StaffId]:
                        return set() if running else {self.owner.id}
                    with (mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
                          mock.patch.object(time, "sleep", side_effect=sleep)):
                        self.assertFalse(wait_for_rows(observe, {self.owner.id}, running=running))
                    self.assertEqual(sum(delays), limit)
                    self.assertEqual(delays, [poll] * int(limit / poll))

    def test_the_operation_deadline_shortens_both_waits_and_the_poll_delay(self) -> None:
        from scripts.agents import worker_lifecycle
        from scripts.lint.memory_test_support import write_config_fixture
        from scripts.production import unit_move as moving

        wait_for_rows = cast(Callable[..., bool], getattr(moving, "_wait_folder_rows"))
        _ = write_config_fixture(self.configuration,
            "rename_live_wait_seconds=20\nrename_run_stop_wait_seconds=20\nrename_poll_seconds=10\n")
        for running in (False, True):
            with self.subTest(running=running):
                clock = [100.0]
                delays: list[float] = []
                def sleep(seconds: float) -> None:
                    delays.append(seconds)
                    clock[0] += seconds
                def observe() -> set[staff.StaffId]:
                    return set() if running else {self.owner.id}
                with (mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
                      mock.patch.object(time, "sleep", side_effect=sleep),
                      worker_lifecycle.operation_deadline(deadline=101.5)):
                    self.assertFalse(wait_for_rows(observe, {self.owner.id}, running=running))
                self.assertEqual(delays, [1.5])

    def test_expired_deadline_runs_no_git_command(self) -> None:
        from scripts.agents import worker_lifecycle
        from scripts.production import unit_move as moving

        with (mock.patch.object(time, "monotonic", return_value=100),
              worker_lifecycle.operation_deadline(deadline=99),
              mock.patch.object(subprocess, "run") as command):
            with self.assertRaises(worker_lifecycle.OperationDeadlineExpired):
                _ = moving.git(self.source, "status", "--porcelain")
        command.assert_not_called()


class FolderMoveReviewTests(FolderRenameFixture):
    @override
    def setUp(self) -> None:
        super().setUp()
        from scripts.agents import shutdown

        _ = self.enterContext(mock.patch.object(shutdown, "rename_send_notice"))

    def test_f005_transfer_uses_the_same_staff_row_lock(self) -> None:
        import fcntl
        import io
        from contextlib import redirect_stdout
        from zoneinfo import ZoneInfo
        from scripts.production import staff_move, transfer_unit
        from scripts.production.production_doc import Production
        from scripts.production.staff_test_support import fixture_member

        parent = fixture_member("showrunner", name="receiving")
        document = self.checkout / "receiving-production.md"
        _ = document.write_text("# Receiving production\n")
        production = Production(document, "receiving", "main",
                                self.checkout, self.checkout / "production.log", ZoneInfo("UTC"), parent)
        request = transfer_unit.UnitTransfer(self.owner, parent, production, "source")
        lock = self.staff_file.parent / "rows" / f"{self.owner.id}.lock"
        def move_projection(*_arguments: object, **_options: object) -> None:
            with lock.open("a") as handle:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with (mock.patch.object(transfer_unit, "build", return_value=request),
              mock.patch.object(staff, "row_operation", wraps=staff.row_operation) as row_lock,
              mock.patch.object(staff_move, "move_unit", side_effect=move_projection) as projection,
              redirect_stdout(io.StringIO())):
            self.assertEqual(transfer_unit.apply("folder-production", "source", production.name), request)
        row_lock.assert_called_once_with(str(self.owner.id))
        projection.assert_called_once()
        self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, parent=staff.ReportsTo(parent.id)))

    def test_f006_hard_kill_states_finish_without_cleanup_or_automatic_starts(self) -> None:
        from scripts.agents import shutdown

        for step, explicit_branch in (("stop", ""), ("move", ""), ("publish", ""), ("move", "feature")):
            with self.subTest(step=step, explicit_branch=explicit_branch), saved_fixture(self.root) as restore, ExitStack() as recovery:
                _ = recovery.callback(restore)
                arguments = ["rename", f"folder-production/{self.old_name}", self.new_name]
                if explicit_branch:
                    arguments.extend(("--to-branch", explicit_branch))

                def rename_command() -> subprocess.CompletedProcess[str]:
                    return invoke_cli(shutdown, lambda: shutdown.main(arguments), arguments, dict(os.environ), self.checkout)

                worker = fixture_worker("stopped", self.owner.id)
                _ = self.git("worktree", "lock", "--reason", f"staff:{self.owner.id}", str(self.source))
                if step in ("move", "publish"):
                    _ = self.git("worktree", "move", "--force", "--force", str(self.source), str(self.destination))
                if step == "publish":
                    _ = self.git("branch", "-m", explicit_branch or "destination", cwd=self.destination)
                    _ = staff.set_worktree(self.owner.id, staff.PresentWorktree(remote.local_machine(), self.destination),
                                           expected=self.owner.worktree)
                backend = FolderSessionFixture(self.owner, live=False)
                with backend.installed(), mock.patch.object(shutdown, "rename_repair_displays", return_value=False):
                    result = rename_command()
                    self.assertEqual(result.returncode, 0, result.stderr)
                    # Nate: "i don't want links at the old path".
                    self.assertFalse(os.path.lexists(self.source))
                    self.assertEqual(self.git("branch", "--show-current", cwd=self.destination), explicit_branch or "destination")
                    self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name="destination", former_names=(self.owner.name,),
                        worktree=staff.PresentWorktree(remote.local_machine(), self.destination)))
                    self.assertEqual(staff.by_id(worker.id), worker)
                    self.assertEqual((backend.starts, backend.stops), ([], []))
                    self.assertFalse(backend.live)
                    # sdlc 2026-12-02: the rename stops nothing; an idle worker needs a dispatch, not a restart.
                    output = (result.stdout + result.stderr).splitlines()
                    director = [line for line in output if f"agents restart --only {self.owner.id}" in line]
                    self.assertEqual(len(director), 1, result.stdout + result.stderr)
                    self.assertRegex(director[0], f"^info: .+: was already stopped; agents restart --only {self.owner.id}$")
                    self.assertEqual([line for line in output if worker.id in line], [])
                    self.assertEqual([line for line in output if "idle worker" in line],
                                     ["info: 1 idle worker not running; a dispatch starts them"])
                    before = file_versions(self.root)
                    rerun = rename_command()
                    self.assertEqual(rerun.returncode, 0, rerun.stderr)
                    self.assertEqual(rerun.stdout, "unchanged\n")
                    self.assertEqual(rerun.stderr, "1 worker name unchanged: no qualified prefix for destination\n")
                    self.assertNotIn("agents restart", rerun.stdout + rerun.stderr)
                    self.assertEqual(file_versions(self.root), before)
                    self.assertEqual((backend.starts, backend.stops), ([], []))

    def test_rename_keeps_the_live_session_without_a_start(self) -> None:
        from scripts.lint.memory_test_support import write_config_fixture
        from scripts.agents import shutdown

        _ = write_config_fixture(self.configuration, "rename_live_wait_seconds=0.01\nrename_poll_seconds=0.001\n")
        restore = self.enterContext(saved_fixture(self.root))
        for state in ("idle", "native director and MCP", "native director and MCP with worker",
                      "native director and MCP with worker caller", "native director and MCP with worker identity unknown"):
            with self.subTest(state=state), ExitStack() as scope:
                restore()
                backend = FolderSessionFixture(self.owner, live=True)
                workers = [fixture_worker("active", self.owner.id)] if "with worker" in state else []
                if state.startswith("native director and MCP"):
                    caller = os.getpid()
                    parents = {caller: 998044, 998044: 998040, 998040: 1,
                               998041: 998040, 998042: 998041, 998043: 998041, 998051: 998041}
                    if state.endswith("worker caller"):
                        parents[998044] = 998051
                    def parent(pid: int) -> int:
                        return parents.get(pid, 0)
                    def conversation(identity: str) -> herdr.LiveConversation:
                        return herdr.LiveConversation("claude", (998051 if workers and identity == workers[0].current_session else 998041,))
                    def native(pid: int, _kind: str) -> pane_reader.NativeAgentProcess:
                        if pid == 998051 and state.endswith("identity unknown"):
                            raise ValueError("fixture worker identity is unknown")
                        identity = workers[0].current_session if workers and pid == 998051 else self.owner.current_session
                        return pane_reader.NativeAgentProcess(pane_reader.EnvironmentThread(identity), "fixture-start", {})
                    _ = scope.enter_context(mock.patch.object(unit_move, "processes_inside",
                        return_value=[caller, 998040, 998041, 998042, 998043, 998044, *([998051] if workers else [])]))
                    _ = scope.enter_context(mock.patch.object(pane_record, "process_parent", side_effect=parent))
                    _ = scope.enter_context(mock.patch.object(herdr, "read_conversation", side_effect=conversation))
                    _ = scope.enter_context(mock.patch.object(pane_reader, "native_process", side_effect=native))
                messages: list[str] = []

                def deliver(recipient: str, key: str, text: str) -> None:
                    del key
                    if recipient == str(self.owner.id):
                        messages.append(text)

                with (backend.installed(), mock.patch.object(shutdown, "rename_repair_displays", return_value=False),
                      mock.patch.object(shutdown, "rename_send_notice", side_effect=deliver),
                      mock.patch.object(restart, "start_row", side_effect=OSError("fixture launch failure")) as start):
                    result = self.command()
                self.assertEqual(result.returncode, 0, result.stderr)
                start.assert_not_called()
                command = f"agents restart --all --only {self.owner.id}"
                lines = [line for line in (result.stdout + result.stderr).splitlines() if command in line]
                notice = f"{self.new_name}: the folder moved while its session runs; when it is idle, run {command}"
                self.assertEqual(lines, [] if workers else [notice])
                self.assertEqual(len(messages), 1)
                if workers:
                    self.assertEqual(messages[0], f"The unit director is now named {self.new_name}. Continue the current work.")
                else:
                    for part in (self.new_name, str(self.source), str(self.destination), "gone", "each command", "each file", "restart"):
                        self.assertIn(part, messages[0])
                    self.assertNotIn("Continue the current work", messages[0])
                self.assertTrue(backend.live)
                self.assertEqual(backend.starts, [])
                self.assertEqual(backend.stops, [])
                if workers:
                    self.assertTrue(self.source.is_dir())
                    self.assertFalse(self.destination.exists())
                    self.assertEqual(self.git("branch", "--show-current", cwd=self.source), "cargo-liner-source")
                    self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name="destination", former_names=(self.owner.name,)))
                    self.assertEqual(staff.by_id(workers[0].id), workers[0])
                    self.assertIn("folder and branch kept", result.stdout)
                else:
                    # Nate: "i don't want links at the old path".
                    self.assertFalse(os.path.lexists(self.source))
                    self.assertTrue(self.destination.is_dir())
                    self.assertEqual(self.git("branch", "--show-current", cwd=self.destination), "destination")
                    self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name="destination", former_names=(self.owner.name,),
                        worktree=staff.PresentWorktree(remote.local_machine(), self.destination)))

    def test_f007_no_lifecycle_call_starts_after_the_shared_deadline(self) -> None:
        from scripts.agents import worker_lifecycle

        _ = fixture_worker("idle-worker", self.owner.id)
        running = {self.owner.id}
        clock = [100.0]
        calls: list[tuple[str, staff.StaffId, float]] = []
        def observe(rows: Iterable[staff.StaffRow], _record: staff.StaffSnapshot) -> list[staff.StaffRow]:
            return [row for row in rows if row.id in running]
        def stop(row: staff.StaffRow, _client: object, **_options: object) -> bool:
            calls.append(("stop", row.id, clock[0]))
            running.remove(row.id)
            clock[0] += 1
            return True
        def start(row: staff.StaffRow, _record: staff.StaffSnapshot, _client: object, **_options: object) -> str:
            calls.append(("start", row.id, clock[0]))
            running.add(row.id)
            return "fixture-pane"
        with (mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
              worker_lifecycle.operation_deadline(deadline=100.25),
              mock.patch.object(restart, "live_members", side_effect=observe),
              mock.patch.object(restart, "stop_row", side_effect=stop),
              mock.patch.object(restart, "start_row", side_effect=start),
              mock.patch.object(os, "kill", side_effect=AssertionError("No real signal is allowed"))):
            try:
                _ = unit_move.move_folder(self.owner.id, self.destination, branch="cargo-liner-destination")
            except worker_lifecycle.OperationDeadlineExpired:
                pass
        self.assertEqual(calls, [("stop", self.owner.id, 100.0)])
        self.assertTrue(self.source.exists())
        self.assertFalse(self.destination.exists())
        self.assertEqual(staff.by_id(self.owner.id), self.owner)

    def test_f007_late_observations_never_count_as_success(self) -> None:
        from scripts.agents import worker_lifecycle

        wait_for_rows = cast(Callable[..., bool], getattr(unit_move, "_wait_folder_rows"))
        for running in (False, True):
            with self.subTest(running=running):
                clock = [100.0]
                def observe() -> set[staff.StaffId]:
                    clock[0] = 101.0
                    return {self.owner.id} if running else set()
                with (mock.patch.object(time, "monotonic", side_effect=lambda: clock[0]),
                      worker_lifecycle.operation_deadline(deadline=100.25)):
                    self.assertFalse(wait_for_rows(observe, {self.owner.id}, running=running))
        with (mock.patch.object(time, "monotonic", return_value=100.0),
              worker_lifecycle.operation_deadline(deadline=99.0)):
            expired_observe = mock.Mock(return_value={self.owner.id})
            try:
                settled = wait_for_rows(expired_observe, {self.owner.id}, running=True)
            except worker_lifecycle.OperationDeadlineExpired:
                settled = False
            self.assertFalse(settled)
            expired_observe.assert_not_called()

    def test_f009_missing_source_refuses_another_worktree_of_the_same_repository(self) -> None:
        _ = self.git("worktree", "remove", "--force", "--force", str(self.source))
        _ = self.git("worktree", "add", "-b", "another", str(self.destination))
        self.assertEqual(self.git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=self.destination),
                         self.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
        before = file_versions(self.root)
        backend = FolderSessionFixture(self.owner, live=False)
        arguments = ["move-folder", "--unit", str(self.owner.id), "--to", str(self.destination)]
        with backend.installed():
            result = invoke_cli(unit_move, lambda: unit_move.main(arguments), arguments, dict(os.environ), self.checkout)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("destination already exists", result.stderr)
        self.assertEqual(staff.by_id(self.owner.id), self.owner)
        self.assertEqual(file_versions(self.root), before)
        self.assertEqual((backend.starts, backend.stops), ([], []))

    def test_f009_pending_move_refuses_another_worktree_on_the_requested_branch(self) -> None:
        _ = self.git("worktree", "lock", "--reason", f"staff:{self.owner.id}", str(self.source))
        renamed = self.owner
        _ = self.git("worktree", "remove", "--force", "--force", str(self.source))
        _ = self.git("worktree", "add", "-b", "cargo-liner-destination", str(self.destination))
        _ = (self.destination / "foreign-work.txt").write_text("Another unit owns this work.\n")
        registered = self.git("worktree", "list", "--porcelain")
        before = file_versions(self.root)
        backend = FolderSessionFixture(renamed, live=False)
        displays = RenameDisplays(renamed)
        displays.pane = displays.tab = renamed.name
        with backend.installed(), displays.installed():
            result = self.command()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("destination already exists", result.stderr)
        self.assertEqual(staff.by_id(renamed.id), renamed)
        self.assertEqual(file_versions(self.root), before)
        self.assertEqual(self.git("worktree", "list", "--porcelain"), registered)
        self.assertEqual((backend.starts, backend.stops), ([], []))
        self.assertEqual(displays.commands, [])

    def test_f019_folder_move_and_rename_recover_as_distinct_pending_operations(self) -> None:
        for operation in ("folder", "rename"):
            with self.subTest(operation=operation), saved_fixture(self.root) as restore, ExitStack() as recovery:
                _ = recovery.callback(restore)
                _ = self.git("worktree", "lock", "--reason", f"staff:{self.owner.id}", str(self.source))
                _ = self.git("worktree", "move", "--force", "--force", str(self.source), str(self.destination))
                backend = FolderSessionFixture(self.owner, live=False)
                displays = RenameDisplays(self.owner)
                displays.pane = displays.tab = self.owner.name
                with backend.installed(), displays.installed():
                    if operation == "folder":
                        arguments = ["move-folder", "--unit", str(self.owner.id), "--to", str(self.destination)]
                        result = invoke_cli(unit_move, lambda: unit_move.main(arguments), arguments,
                                            dict(os.environ), self.checkout)
                    else:
                        result = self.command()
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertEqual(result.stdout.splitlines()[-1], "done")
                name = "source" if operation == "folder" else "destination"
                self.assertEqual(staff.by_id(self.owner.id), replace(self.owner, name=name,
                    former_names=(self.owner.name,) if operation == "rename" else (),
                    worktree=staff.PresentWorktree(remote.local_machine(), self.destination)))
                self.assertEqual(self.git("branch", "--show-current", cwd=self.destination),
                                 name if operation == "rename" else "cargo-liner-source")
                self.assertEqual((displays.pane, displays.tab), (name, name))
                self.assertEqual((self.destination / "kept.txt").read_text(), "Keep this work.\n")
                self.assertEqual((backend.starts, backend.stops), ([], []))

    def test_git_timeout_reports_a_rename_error_and_a_move_anomaly(self) -> None:
        from scripts.agents import shutdown

        real_git = unit_move.git
        def git(folder: Path, *arguments: str) -> str:
            if arguments[:2] == ("worktree", "lock"):
                raise subprocess.TimeoutExpired(["git", *arguments], 0.01)
            return real_git(folder, *arguments)
        for entry in ("unit_move", "rename"):
            with self.subTest(entry=entry), saved_fixture(self.root) as restore, ExitStack() as recovery:
                _ = recovery.callback(restore)
                backend = FolderSessionFixture(self.owner, live=False)
                with (backend.installed(), mock.patch.object(unit_move, "git", side_effect=git),
                      mock.patch.object(shutdown, "rename_repair_displays", return_value=False)):
                    if entry == "rename":
                        result = self.command()
                    else:
                        arguments = ["move-folder", "--unit", str(self.owner.id), "--to", str(self.destination)]
                        result = invoke_cli(unit_move, lambda: unit_move.main(arguments), arguments,
                                            dict(os.environ), self.checkout)
                if entry == "rename":
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("rename: error:", result.stderr)
                    self.assertEqual(len(result.stderr.splitlines()), 1)
                else:
                    self.assertIn("anomaly", result.stderr.lower())
                self.assertNotIn("Traceback", result.stdout + result.stderr)
                self.assertTrue(self.source.exists())
                self.assertFalse(self.destination.exists())

    def test_git_timeout_reports_a_transfer_error_without_a_traceback(self) -> None:
        from scripts.production import transfer_unit

        arguments = ["apply", "demo", "alpha", str(self.checkout / "production.md")]
        before = file_versions(self.root)
        with mock.patch.object(transfer_unit, "apply", side_effect=subprocess.TimeoutExpired(["git", "status"], 0.01)):
            result = invoke_cli(transfer_unit, lambda: transfer_unit.main(arguments), arguments,
                                dict(os.environ), self.checkout)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("transfer_unit: error:", result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertNotIn("Traceback", result.stdout + result.stderr)
        self.assertEqual(file_versions(self.root), before)


if __name__ == "__main__":
    _ = unittest.main()

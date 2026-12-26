#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Integration tests for the durable unit progress history."""

from __future__ import annotations

from scripts.direct import pass_record as pass_recorder

from scripts.agents import remote

from scripts.lib.stop_injection_test_support import InjectedStop, stop_once

from scripts.lib.test_models_registry import write_registry
from scripts.lib import atomic_file, conf_reads, git_files, models_registry
from scripts.lib.conf_fixture import write_session_retries_fixture
from scripts.lib import session_folder, unit_runs
from scripts.lib.unit_runs_test_support import bind_private_run_roots
from scripts.agents import detached_runs
from scripts.usage.agents_log import Assignment

import argparse
import fcntl
import hashlib
import io
import json
import os
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import chdir, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
from itertools import product
from pathlib import Path
from typing import ClassVar, Literal, TextIO, cast, override
from unittest.mock import ANY, patch

from scripts.production import change_review, checkpoint_store, session_staff, staff, stranded_checkpoints, unit_config, unit_phases
from scripts.production.staff_test_support import (
    StaffTestCase, isolated_staff_file, isolated_source_readers, source_environment,
    fixture_member, fixture_worker, fixture_runtime_id, fixture_session, recorded_showrunner, recorded_unit,
)
from scripts.direct import phase_paths, phase_reservation, phase_table, plan_history, progress_history, recorder_state, subagent_reviews, work_record
# These regressions check the private verifier's semantic result before wait closure.
from scripts.direct.progress_history import _supplier_message  # pyright: ignore[reportPrivateUsage]
from scripts.direct.recorder_fixture import invoke_recorder
from scripts.direct.findings_test_support import STANDARD_CONFIG, invoke_findings
from scripts.direct.test_phase_reservation import isolate_fixture_git, make_fixture_worktree, model_worktree_environment
from scripts.history.rounds import load_phases
from scripts.history import history as stage_history
from scripts.herdr import herdr, worker_panes
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.py_floor_test_support import seed_interpreter_cache
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production.cli_fixture import invoke_cli


SCRIPT = Path(__file__).with_name("progress_history.py")
BOARD = Path(__file__).with_name("board.sh")
# Four reports per finished phase, as (raw percent, percent of the phase's time
# already spent): the shape of startup-polish Phase 5's history on 2026-10-03.
# Looked up at the exact number, each raw percent answers with its own time
# spent -- 78 says 40, 82 says 20, 84 says 55, 86 says 15 -- so four ticks a few
# points apart drew four ETAs hours apart.
SWING_REPORTS: tuple[tuple[int, int], ...] = ((86, 15), (82, 20), (78, 40), (84, 55))
SUMMARY_HEADER = ["Scope", "%", "Elapsed", "ETA", "Unchanged", "ETA low", "ETA high"]
DIRECT_DISPLAY_SETTINGS = "plan_history.max_rate_factor=2.0\nboard.max_note_chars=72\n"


def setUpModule() -> None:
    """Remove the runner's own session: a dispatch would read its live transcript for the director model."""
    unittest.enterModuleContext(patch.dict(os.environ))
    for key in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
        _ = os.environ.pop(key, None)


def recorder_parser() -> argparse.ArgumentParser:
    builder = vars(progress_history).get("_build_parser")
    if not callable(builder):
        raise AssertionError("progress recorder parser is unavailable")
    return cast(Callable[[], argparse.ArgumentParser], builder)()


def recorder_handler(name: str) -> Callable[[argparse.Namespace], progress_history.InterruptedWorkerPasses | None]:
    handler = vars(progress_history).get(name)
    if not callable(handler):
        raise AssertionError(f"progress recorder handler is unavailable: {name}")
    return cast(Callable[[argparse.Namespace], progress_history.InterruptedWorkerPasses | None], handler)


class ProgressHistoryTests(unittest.TestCase):
    repository_seed: ClassVar[Path]
    root: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    history_dir: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    working_dir: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    config_file: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    models_config_file: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    team_slot: str  # pyright: ignore[reportUninitializedInstanceVariable]
    last_recorder_stderr: str = ""

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        fixture = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.repository_seed = fixture / "repo"
        _ = subprocess.run(["git", "init", "-b", "feature/rubric", str(cls.repository_seed)],
                           check=True, capture_output=True, text=True, env=fixture_git_environment(fixture))

    @override
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {"UNIT_SYNC_WRITES": "0"}))
        _ = self.enterContext(patch.object(progress_history, "platform", "linux"))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        isolate_fixture_git(self, self.root)
        _ = self.enterContext(patch.object(unit_runs, "RUN_ROOT", self.root / "unit"))
        unit_runs.RUN_ROOT.mkdir()
        _ = self.enterContext(patch.object(unit_runs, "FORMER_RUN_ROOT", self.root / "former"))
        cache = self.root / "cache"
        seed_interpreter_cache(cache)
        self.enterContext(patch.dict(os.environ, {"CLAUDE_PYTHON": "", "XDG_CACHE_HOME": str(cache)}))
        self.enterContext(patch.dict(os.environ, source_environment(self.root / "sources")))
        self.enterContext(isolated_source_readers())
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        _ = (self.root / "staff.json").write_text(json.dumps({"schema": 2, "rows": []}))
        _ = fixture_member("showrunner", name="recorder")
        self.history_dir = self.root / "history"
        self.working_dir = self.root / "bevy_hana_rubric"
        _ = shutil.copytree(self.repository_seed, self.working_dir)
        # Pin the report interval and the timezone: without both, the clock line
        # renders from the machine's own direct.conf and local offset, and the
        # expected header would differ per machine.
        self.config_file = self.root / "direct.conf"
        write_session_retries_fixture(self.config_file.parent)
        self.write_interval(180)
        # The temporary home's registry path. Named so the digest hashes a file
        # the test controls rather than the machine's own models.conf, which
        # would differ per machine and per registry edit. write_models_registry
        # writes to this same path: one file, so arm-review resolves the agent
        # the test wrote instead of reading an empty one beside it.
        self.team_slot = ""
        self.models_config_file = self.root / "models.conf"
        _ = write_registry(self.models_config_file)
        run_process = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if len(command) < 2 or Path(command[1]).resolve() != SCRIPT.with_name("phase_table.py"):
                return run_process(command, **options)
            environment = cast(dict[str, str], options.get("env", os.environ.copy()))
            directory = Path(cast(str | Path, options.get("cwd") or Path.cwd()))
            result = invoke_cli(phase_table, phase_table.main, command[2:], environment, directory)
            if options.get("check"):
                result.check_returncode()
            return result

        _ = self.enterContext(patch.object(subprocess, "run", side_effect=run))

    def test_active_dispatch_returns_saved_launcher(self) -> None:
        from scripts.lib.atomic_file import write_text_atomic

        parent = fixture_member("unit", name="active-holder", parent=fixture_member("showrunner", name="active-owner").id)
        worker = fixture_worker("impl", parent.id)
        run = self.root / "active-run"
        path = run / "progress_history_state.json"
        command = ["bash", "assign.sh", "a path with spaces"]
        fields = {"owner_staff_id": parent.id,
                  "open_phases": [{"id": "1", "instance_id": "phase-1", "status": "active"}],
                  "pass": {"impl": {"status": "active", "instance_id": "same-pass", "worker_id": worker.id,
                                    "team_slot": "impl", "phase": {"id": "1", "instance_id": "phase-1"},
                                    "launcher_command": command}}}
        write_text_atomic(path, json.dumps(fields))
        write_text_atomic(run / "impl_worker_impl.json", json.dumps({"staff_id": worker.id, "slot": "impl"}))
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.assertEqual(progress_history.active_dispatch(worker.id, run), progress_history.ActiveDispatch("same-pass", tuple(command)))
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        command.extend(["--to", worker.name])
        write_text_atomic(path, json.dumps(fields))
        self.assertEqual(progress_history.active_dispatch(worker.id, run), progress_history.ActiveDispatch("same-pass", tuple(command)))
        renamed = staff.rename(worker.id, "renamed-impl")
        self.assertEqual(progress_history.active_dispatch(worker.id, run),
                         progress_history.ActiveDispatch("same-pass", (*command[:-1], renamed.name)))
        replacement = fixture_worker("impl", parent.id, runtime_id=fixture_runtime_id("replacement-impl"))
        self.assertIsInstance(progress_history.active_dispatch(replacement.id, run), progress_history.NoActiveDispatch)
        other_parent = fixture_member("showrunner", name="foreign-active-owner")
        foreign = fixture_worker("foreign", other_parent.id)
        passes = cast(dict[str, dict[str, object]], fields["pass"])
        passes["foreign"] = {**passes["impl"], "worker_id": foreign.id}
        write_text_atomic(path, json.dumps(fields))
        self.assertIsInstance(progress_history.active_dispatch(foreign.id, run), progress_history.NoActiveDispatch)
        del passes["foreign"]
        write_text_atomic(path, json.dumps(fields))
        before = path.read_bytes(), path.stat().st_mtime_ns
        resolved = progress_history.resolve_worker_pass(cast(dict[str, object], fields), renamed.current_session)
        self.assertIsInstance(resolved, progress_history.ResolvedWorkerPass)
        assert isinstance(resolved, progress_history.ResolvedWorkerPass)
        self.assertEqual((resolved.worker_name, resolved.pass_instance_id), (renamed.name, "same-pass"))
        from scripts.direct import worker_state
        self.assertEqual(worker_state.worker_record_path(run, renamed.name, "impl"), run / "impl_worker_impl.json")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        passes["impl"]["status"] = "completed"
        write_text_atomic(path, json.dumps(fields))
        self.assertIsInstance(progress_history.active_dispatch(worker.id, run), progress_history.NoActiveDispatch)
        write_text_atomic(path, "{broken")
        self.assertIsInstance(progress_history.active_dispatch(worker.id, run), progress_history.ActiveDispatchUnavailable)

    def test_config_digest_reads_without_catalog_sync_and_keeps_the_inherited_launch_text(self) -> None:
        settings = self.root / "digest-settings"
        settings.mkdir()
        _ = (settings / "direct.conf").write_text("fixture=1\n")
        log = self.root / "unexpected-sync"
        script = self.root / "scripts/agents/sync_codex_catalog.sh"
        script.parent.mkdir(parents=True)
        _ = script.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(log)!r}).touch()\n")
        script.chmod(0o755)
        reads = self.root / "config-reads"
        registry = settings / "models.conf"
        original = self.models_config_file.read_text()
        _ = registry.write_text(original)
        _ = (settings / "cli.conf").write_text("[interactive]\n")
        snapshot_key = models_registry.OPERATION_ENVIRONMENT[0]
        configuration = models_registry.launch_snapshot({"CONF_DIR": str(settings)})
        snapshot = configuration.environment({})[snapshot_key]
        expected = hashlib.sha256(original.encode() + b"fixture=1\n").hexdigest()[:12]
        for inherited, registry_text in ((False, original), (True, original + "# later edit\n")):
            _ = reads.write_text("")
            _ = registry.write_text(registry_text)
            with self.subTest(inherited=inherited), patch.object(pass_recorder, "inherited_registry_text", wraps=pass_recorder.inherited_registry_text) as launches, patch.object(models_registry, "__file__", str(script.parent.parent / "lib/models_registry.py")), patch.dict(os.environ, {
                "HOME": str(self.root), "CONF_DIR": str(settings), "MODELS_CONFIG_FILE": str(registry),
                "MODELS_CONFIG_TIER_ONLY": "0", "CODEX_CATALOG_SYNC_STATE_FILE": str(self.root / "missing-sync-state"),
                snapshot_key: snapshot if inherited else "",
            }):
                # Verify that each call uses the configuration for its own environment.
                with conf_reads.record_reads(reads):
                    self.assertEqual(pass_recorder.config_digest(), expected)
                self.assertIn("direct", reads.read_text().splitlines())
                self.assertFalse(log.exists(), "progress telemetry ran catalog synchronization")
                self.assertEqual(launches.call_count, int(inherited), "telemetry decoded unexpected inherited text")

    def test_review_trial_counts_rerun_findings_as_code(self) -> None:
        self.write_full_config()
        session = self.start_run("rerun-findings", 71_000)
        self.start_phase(session, 71_010)
        _ = self.run_findings(session, "open", "--severity", "minor", "--title", "Claim blocks retry",
                              "--caught-by", "worker", "--lens", "rerun", at=71_020)
        self.assertEqual(self.run_command("review-trial", "--session-dir", str(session), at=71_030),
                         "review trial: ux 0 findings, code 1 findings, review-worker minutes 0, "
                         + "ux check minutes 0, ux repair minutes 0")

    def test_production_resolver_uses_staff_without_a_plan_header(self) -> None:
        document = self.root / "example-production.md"
        _ = document.write_text("# Production\n")
        member = recorded_unit("Example", "unit-a", self.working_dir, document, plan="unit-plan.md")
        plan = self.working_dir / "unit-plan.md"
        _ = plan.write_text("# Unit plan\n")
        for field in ("project_plan_doc", "plan_doc"):
            with self.subTest(field=field):
                identity = progress_history.resolve_production_unit({
                    "owner_staff_id": member.id, "working_dir": str(self.working_dir), field: plan.name,
                    "production": "old-production", "unit": "old-unit",
                })
                self.assertEqual(identity, progress_history.ProductionUnitIdentity("Example", "unit-a"))
        receiving = self.root / "receiving-production.md"
        _ = receiving.write_text("# Receiving production\n")
        parent = recorded_showrunner("Receiving", receiving)
        _ = staff.move(member.id, staff.ReportsTo(parent.id))
        self.assertEqual(progress_history.resolve_production_unit({"owner_staff_id": member.id}),
                         progress_history.ProductionUnitIdentity("Receiving", "unit-a"))

    def test_set_unit_rebinds_ledger_identity_without_changing_run_history(self) -> None:
        run = self.start_run("identity", 1760658000)
        state = run / "progress_history_state.json"
        before = cast(dict[str, object], json.loads(state.read_text()))
        parent = fixture_member("showrunner", name="receiving")
        row = fixture_member("unit", name="builders", parent=parent.id)
        _ = self.run_command("set-unit", "--session-dir", str(run), "--production", "receiving",
                             "--unit", "builders", at=1760658001)
        after = cast(dict[str, object], json.loads(state.read_text()))
        self.assertEqual(after.pop("owner_staff_id"), row.id)
        for key in ("working_dir", "worktree", "branch"):
            _ = before.pop(key, None)
        before["main_agent"] = {key: value for key, value in cast(dict[str, object], before["main_agent"]).items()
                                if key not in ("family", "session_id")}
        self.assertEqual(after, before)

    def test_set_unit_replaces_run_names_with_the_fixed_staff_id(self) -> None:
        run = self.start_run("named-owner", 1760658000)
        path = run / "progress_history_state.json"
        state = self.read_state(run)
        state.update(production="old-production", unit="old-unit")
        _ = path.write_text(json.dumps(state))
        parent = fixture_member("showrunner", name="receiving")
        row = fixture_member("unit", name="builders", parent=parent.id)
        _ = self.run_command("set-unit", "--session-dir", str(run), "--production", parent.name,
                             "--unit", row.name, at=1760658001)
        current = self.read_state(run)
        self.assertEqual(current[unit_runs.OWNER_FIELD], row.id)
        self.assertNotIn("production", current)
        self.assertNotIn("unit", current)

    def test_set_unit_selects_the_staff_name_when_another_document_uses_that_name(self) -> None:
        run = self.start_run("staff-name-owner", 1760658000)
        hana = fixture_member("showrunner", name="hana",
                              doc=staff.LiveDoc(remote.local_machine(), self.root / "tool-based-ui-production.md"))
        _ = fixture_member("unit", name="alpha", parent=hana.id)
        owner = fixture_member("showrunner", name="tool-based-ui",
                               doc=staff.LiveDoc(remote.local_machine(), self.root / "other-production.md"))
        unit = fixture_member("unit", name="alpha", parent=owner.id)
        _ = self.run_command("set-unit", "--session-dir", str(run), "--production", "tool-based-ui",
                             "--unit", "alpha", at=1760658001)
        state = cast(dict[str, object], json.loads((run / "progress_history_state.json").read_text()))
        self.assertEqual(state[unit_runs.OWNER_FIELD], unit.id)

    def test_set_unit_does_not_select_a_showrunner_by_its_document_name(self) -> None:
        run = self.start_run("document-name-owner", 1760658000)
        owner = fixture_member("showrunner", name="hana",
                               doc=staff.LiveDoc(remote.local_machine(), self.root / "tool-based-ui-production.md"))
        _ = fixture_member("unit", name="alpha", parent=owner.id)
        path = run / "progress_history_state.json"
        before = path.read_bytes()
        environment = os.environ.copy()
        self.isolate_recorder_roots(environment)
        self.isolate_identity(environment)
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "set-unit", "--session-dir", str(run),
             "--production", "tool-based-ui", "--unit", "alpha"],
            env=environment, capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("tool-based-ui/alpha: no unique unit staff row", result.stderr)
        self.assertEqual(path.read_bytes(), before)

    def test_event_write_syncs_by_default_and_flushes_without_sync_for_disposable_state(self) -> None:
        append = cast(Callable[[dict[str, object], dict[str, object]], None], vars(pass_recorder)["append_event"])
        history = self.root / "sync-event.jsonl"

        def flushed(descriptor: int) -> None:
            self.assertGreaterEqual(descriptor, 0)
            self.assertTrue(history.read_text())

        for durable in (True, False):
            with self.subTest(durable=durable), patch.dict(os.environ), patch.object(os, "fsync", side_effect=flushed) as sync:
                if durable:
                    _ = os.environ.pop("UNIT_SYNC_WRITES", None)
                else:
                    os.environ["UNIT_SYNC_WRITES"] = "0"
                append({"history_file": str(history)}, {"event_type": "probe"})
                self.assertEqual(sync.call_count, int(durable))
                self.assertEqual(json.loads(history.read_text()), {"event_type": "probe"})
            history.unlink()

    def write_interval(self, seconds: object) -> None:
        _ = write_config_fixture(
            self.config_file,
            f"unit_progress_interval_seconds={seconds}\nrouting_from_round=4\nreview_after_failed_fixes=2\n"
            + DIRECT_DISPLAY_SETTINGS,
        )

    def test_cold_recorder_calls_use_each_home_and_restore_the_callers_configuration(self) -> None:
        caller = self.root / "caller"
        caller.mkdir()
        program = r'''import fcntl, hashlib, json, os, signal, sys
from pathlib import Path
from unittest.mock import patch
from scripts.direct.recorder_fixture import invoke_recorder
from scripts.direct import progress_history
from scripts.lib import conf

root, working = map(Path, sys.argv[1:])
caller = (os.environ.copy(), Path.cwd(), sys.argv.copy(), sys.path.copy(),
          conf.path('user_zone'), {sig: signal.getsignal(sig) for sig in
                          (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)})
plan = working / 'cold-plan.md'
plan.write_text('## Delegation Context\n\n- **Project:** Cold recorder\n')
for number in (1, 2):
    home = root / str(number)
    config = home / '.claude/config'
    config.mkdir(parents=True)
    settings = config / 'direct.conf'
    registry = config / 'models.conf'
    settings.write_text(f'unit_progress_interval_seconds={number * 60}\n')
    registry.write_text(f'registry-{number}\n')
    environment = {**os.environ, 'HOME': str(home), 'USER_ZONE': 'UTC',
                   'UNIT_SYNC_WRITES': '0', 'UNIT_PASS_OWNER': 'launcher',
                   'UNIT_NOW_EPOCH': '1000'}
    for key in ('CONF_DIR', 'UNIT_HISTORY_DIR',
                'CODEX_THREAD_ID', 'CLAUDE_CODE_SESSION_ID'):
        environment.pop(key, None)
    session = home / 'session'
    commands = (
        ['start-run', '--session-dir', str(session), '--working-dir', str(working),
         '--plan-doc', str(plan), '--main-model', 'fixture-model'],
        ['start-phase', '--session-dir', str(session), '--phase-id', '1', '--phase-title', 'First'],
        ['start-pass', '--session-dir', str(session), '--phase-id', '1', '--pass-kind', 'impl', '--activity', 'writing',
         '--called-task', 'direct.implementation', '--called-family', 'codex',
         '--called-model', 'fixture-model'],
    )
    for arguments in commands:
        with patch.object(fcntl, 'flock', wraps=fcntl.flock) as lock:
            result = invoke_recorder(arguments, environment, working, check=True)
        assert [call.args[1] for call in lock.call_args_list][0] == fcntl.LOCK_EX
        assert lock.call_args_list[-1].args[1] == fcntl.LOCK_UN
        assert (session / '.progress_history.lock').exists()
    history, = (home / '.local/state/unit-history/runs').glob('*.jsonl')
    events = [json.loads(line) for line in history.read_text().splitlines()]
    started, = [event for event in events if event['event_type'] == 'pass_started']
    assert started['config_digest'] == hashlib.sha256(registry.read_bytes() + settings.read_bytes()).hexdigest()[:12]
    restored = (os.environ.copy(), Path.cwd(), sys.argv.copy(), sys.path.copy(),
                      conf.path('user_zone'), {sig: signal.getsignal(sig) for sig in caller[-1]})
    assert restored == caller, (restored, caller)
print('two homes isolated; recorder lock retained; caller restored')
'''
        environment = {**os.environ, "HOME": str(caller), "CONF_DIR": str(caller / "config")}
        result = subprocess.run([str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", program, str(self.root), str(self.working_dir)],
                                env=environment, capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("two homes isolated; recorder lock retained; caller restored", result.stdout)

    def isolate_identity(self, environment: dict[str, str]) -> None:
        """Point unit-director detection at the temporary home, not this machine's.

        Every window opening re-detects the unit director, and left alone that
        reads the real session transcript, so the recorded identity would be
        whichever model happens to be running the tests.
        """
        environment["HOME"] = str(self.root)
        _ = environment.pop("CODEX_THREAD_ID", None)
        _ = environment.pop("CLAUDE_CODE_SESSION_ID", None)

    def isolate_recorder_roots(self, environment: dict[str, str]) -> None:
        """Keep every recorder integration inside this test's temporary root."""
        environment["PHASE_TABLE_VAULT"] = str(
            self.root / "vault" / "showrunners"
        )
        environment["STALL_WATCH_STATE_DIR"] = str(self.root / "stall-watch")
        environment["NOTIFIER_STATE_DIR"] = str(self.root / "notifier")
        environment["NOTIFIER_SESSIONS_DIR"] = str(
            self.root / "notifier-sessions"
        )

    def valid_launch_arguments(self, arguments: tuple[str, ...]) -> tuple[str, ...]:
        """Give older recorder cases the phase and failed-gate context they already arrange."""
        if arguments and arguments[0] == "start-pass":
            if "--phase-id" not in arguments:
                session = Path(arguments[arguments.index("--session-dir") + 1])
                state_file = session / "progress_history_state.json"
                if state_file.exists():
                    state = cast(dict[str, object], json.loads(state_file.read_text()))
                    phase = recorder_state.open_phases(state)[-1] if recorder_state.open_phases(state) else {}
                    if phase.get("id"):
                        arguments = (*arguments, "--phase-id", str(phase["id"]))
            if "--pass-kind" in arguments and arguments[arguments.index("--pass-kind") + 1] == "fix":
                if "--fix-cause" not in arguments:
                    arguments = (*arguments, "--fix-cause", "fixture failed gate")
        return arguments

    def run_command(
        self,
        *arguments: str,
        at: int,
        claude_session: str = "",
        codex_session: str = "",
        zone: str = "UTC",
    ) -> str:
        environment = os.environ.copy()
        environment["UNIT_HISTORY_DIR"] = str(self.history_dir)
        environment["CONF_DIR"] = str(Path(self.config_file).parent)
        environment["TZ"] = zone
        environment["USER_ZONE"] = zone
        environment["UNIT_NOW_EPOCH"] = str(at)
        environment["UNIT_PASS_OWNER"] = "launcher"
        # Popped rather than left alone: the suite copies the ambient
        # environment, so a developer running with a worker exported would
        # otherwise see it stamped on every pass these tests record.
        if self.team_slot:
            environment["UNIT_TEAM_ROLE"] = self.team_slot
        else:
            _ = environment.pop("UNIT_TEAM_ROLE", None)
        self.isolate_recorder_roots(environment)
        self.isolate_identity(environment)
        if claude_session:
            environment["CLAUDE_CODE_SESSION_ID"] = claude_session
        if codex_session:
            environment["CODEX_THREAD_ID"] = codex_session
        arguments = self.valid_launch_arguments(arguments)
        result = invoke_recorder(arguments, environment, Path.cwd(), check=True)
        self.last_recorder_stderr = result.stderr
        return result.stdout.strip()

    def run_failing_command(
        self, *arguments: str, at: int, zone: str = "UTC", complete_launch: bool = True
    ) -> subprocess.CompletedProcess[str]:
        environment = os.environ.copy()
        environment["UNIT_HISTORY_DIR"] = str(self.history_dir)
        environment["CONF_DIR"] = str(Path(self.config_file).parent)
        environment["TZ"] = zone
        environment["USER_ZONE"] = zone
        environment["UNIT_NOW_EPOCH"] = str(at)
        environment["UNIT_PASS_OWNER"] = "launcher"
        # Popped rather than left alone: the suite copies the ambient
        # environment, so a developer running with a worker exported would
        # otherwise see it stamped on every pass these tests record.
        if self.team_slot:
            environment["UNIT_TEAM_ROLE"] = self.team_slot
        else:
            _ = environment.pop("UNIT_TEAM_ROLE", None)
        self.isolate_recorder_roots(environment)
        self.isolate_identity(environment)
        if complete_launch:
            arguments = self.valid_launch_arguments(arguments)
        return invoke_recorder(arguments, environment, Path.cwd())

    def invoke_handler(
        self,
        handler: Callable[[argparse.Namespace], progress_history.InterruptedWorkerPasses | None],
        arguments: argparse.Namespace,
        at: int,
        refresh_result: subprocess.CompletedProcess[str] | BaseException,
    ) -> tuple[progress_history.InterruptedWorkerPasses | None, str, str]:
        environment = os.environ.copy()
        environment["UNIT_HISTORY_DIR"] = str(self.history_dir)
        environment["CONF_DIR"] = str(Path(self.config_file).parent)
        environment["UNIT_NOW_EPOCH"] = str(at)
        environment["UNIT_PASS_OWNER"] = "launcher"
        environment["TZ"] = "UTC"
        environment["USER_ZONE"] = "UTC"
        self.isolate_recorder_roots(environment)
        self.isolate_identity(environment)
        # The refresh process starts only when a vault is present.
        Path(environment["PHASE_TABLE_VAULT"]).parent.mkdir(parents=True, exist_ok=True)
        stdout = io.StringIO()
        stderr = io.StringIO()
        if isinstance(refresh_result, BaseException):
            run_patch = patch(
                "scripts.direct.progress_history.subprocess.run",
                side_effect=refresh_result,
            )
        else:
            run_patch = patch(
                "scripts.direct.progress_history.subprocess.run",
                return_value=refresh_result,
            )
        with (
            patch.dict(os.environ, environment, clear=True),
            run_patch,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            returned = handler(arguments)
        return returned, stdout.getvalue(), stderr.getvalue()

    def record_production_member(self, session_dir: Path) -> None:
        state = self.read_state(session_dir)
        plan_path = plan_history.resolve_plan_path(
            Path(cast(str, state["working_dir"])), cast(str, state["project_plan_doc"]))
        document = self.working_dir / "docs" / "example-production.md"
        if not document.exists():
            _ = document.write_text("# Production — Example\n")
        member = recorded_unit("Example", "unit-a", self.working_dir, document,
                               plan=str(plan_path.relative_to(self.working_dir)))
        _ = staff.set_run(member.id, staff.OpenRun(session_dir))

    def no_heading_note(self, name: str, phase_id: str) -> str:
        """The stderr line of start-phase for a run plan with no phase heading."""
        plan = (self.working_dir / "docs" / f"{name}.md").resolve()
        return f"plan: no phase heading read in {plan}; phase {phase_id} starts with no heading\n"

    def start_run(self, name: str, started_at: int, *, unit_owned: bool = False, staff_owned: bool = False) -> Path:
        main_session = f"main-{name}"
        if staff_owned:
            row = fixture_member("showrunner", name=f"run-owner-{name}",
                                 runtime_id=fixture_runtime_id(main_session))
            main_session = row.current_session
        if unit_owned:
            _ = (self.working_dir / ".unit.toml").write_text('plan = "standby"\nresponsibilities = []\n')
            owner = fixture_member("showrunner", name="reservation")
            row = fixture_member("unit", name="reservation", parent=owner.id,
                                 worktree=staff.PresentWorktree(remote.local_machine(), self.working_dir))
            main_session = row.current_session
        session_dir = (unit_runs.RUN_ROOT if unit_owned or staff_owned else unit_runs.ASTRA_RUN_ROOT) / name
        session_dir.mkdir(parents=True)
        plan_path = self.working_dir / "docs" / f"{name}.md"
        plan_path.parent.mkdir(exist_ok=True)
        plan_text = "\n".join(
            (
                "## Delegation Context",
                "",
                "- **Project:** Test project",
                f"- **Project started:** {datetime.fromtimestamp(started_at, UTC).isoformat()}",
                "",
            )
        )
        _ = plan_path.write_text(plan_text, encoding="utf-8")
        _ = self.run_command(
            "start-run",
            "--session-dir",
            str(session_dir),
            "--working-dir",
            str(self.working_dir),
            "--plan-doc",
            str(plan_path.relative_to(self.working_dir)),
            "--main-family",
            "codex",
            "--main-model",
            "gpt-main",
            "--main-effort",
            "xhigh",
            "--main-session-id",
            main_session,
            at=started_at,
        )
        return session_dir

    def start_phase_and_pass(self, session_dir: Path, started_at: int) -> None:
        _ = self.run_command(
            "start-phase",
            "--session-dir",
            str(session_dir),
            "--phase-id",
            "3",
            "--phase-title",
            "Retry handling",
            at=started_at,
        )
        _ = self.run_command(
            "start-pass",
            "--session-dir",
            str(session_dir),
            "--pass-kind",
            "fix",
            "--fix-pass",
            "2",
            "--activity",
            "correcting retry recovery",
            "--called-task",
            "direct.escalation",
            "--called-family",
            "codex",
            "--called-model",
            "gpt-called",
            "--called-effort",
            "high",
            at=started_at + 10,
        )

    def complete_historical_run(self, index: int) -> None:
        started_at = 10_000 + index * 1_000
        session_dir = self.start_run(f"historical-{index}", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        _ = self.run_command(
            "calibrate",
            "--session-dir",
            str(session_dir),
            "--candidate-percent",
            "65",
            at=started_at + 100,
        )
        _ = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--raw-percent",
            "65",
            "--percent",
            "65",
            "--activity",
            "correcting retry recovery",
            at=started_at + 100,
        )
        _ = self.run_command(
            "calibrate",
            "--session-dir",
            str(session_dir),
            "--candidate-percent",
            "65",
            at=started_at + 160,
        )
        _ = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--raw-percent",
            "65",
            "--percent",
            "65",
            "--activity",
            "correcting retry recovery",
            at=started_at + 160,
        )
        _ = self.run_command(
            "finish-pass",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=started_at + 200,
        )
        _ = self.run_command(
            "finish-phase",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=started_at + 400,
        )
        _ = self.run_command(
            "finish-run",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=started_at + 410,
        )

    def seed_calibration_history(
        self,
        name: str,
        cap_stage: str,
        reports: tuple[tuple[int, int], ...],
        phases: int = 5,
    ) -> None:
        """Write finished phases straight into the history the calibrator reads.

        Each report is (raw percent, percent of the phase's time spent), made by
        the identity `start_phase_and_pass` records, so every one is a sample in
        the current run's narrowest scope. Driving hundreds of CLI calls to reach
        the same rows would only slow the suite.
        """
        duration = 10_000
        lines: list[str] = []
        for index in range(phases):
            started_at = 1_000_000 + index * duration
            phase: dict[str, object] = {
                "schema_version": 1,
                "phase_instance_id": f"{name}-{index}",
                "phase_started_at": started_at,
            }
            for raw_percent, spent_percent in reports:
                event: dict[str, object] = {
                    **phase,
                    "event_type": "progress_reported",
                    "timestamp_epoch": started_at + duration * spent_percent // 100,
                    "raw_percent": raw_percent,
                    "percent": raw_percent,
                    "cap_stage": cap_stage,
                    "pass_kind": "fix",
                    "main_agent": {"model": "gpt-main", "effort": "xhigh"},
                    "called_agent": {"model": "gpt-called", "effort": "high"},
                }
                lines.append(json.dumps(event))
            finished: dict[str, object] = {
                **phase,
                "event_type": "phase_finished",
                "status": "completed",
                "timestamp_epoch": started_at + duration,
            }
            lines.append(json.dumps(finished))
        path = self.history_dir / "runs" / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def calibrate_and_report(
        self,
        session_dir: Path,
        raw_percent: int,
        cap_stage: str,
        at: int,
    ) -> tuple[int, str]:
        """Run one tick the way the report contract does: calibrate, then report
        the suggestion. Returns the suggestion and the phase row's ETA cell."""
        calibration_text = self.run_command(
            "calibrate",
            "--session-dir",
            str(session_dir),
            "--candidate-percent",
            str(raw_percent),
            "--cap-stage",
            cap_stage,
            at=at,
        )
        parsed: object = json.loads(calibration_text)  # pyright: ignore[reportAny]
        suggestion = cast(int, cast(dict[str, object], parsed)["suggested_percent"])
        header = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "50",
            "--project-percent",
            "50",
            "--phase-raw-percent",
            str(raw_percent),
            "--phase-percent",
            str(suggestion),
            "--cap-stage",
            cap_stage,
            "--activity",
            "running the last gates",
            at=at,
        )
        return suggestion, self.table_rows(header, SUMMARY_HEADER)[1][3]

    def test_header_and_calibration_use_completed_history(self) -> None:
        for index in range(5):
            self.complete_historical_run(index)

        started_at = 20_000
        session_dir = self.start_run("current", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        calibration_text = self.run_command(
            "calibrate",
            "--session-dir",
            str(session_dir),
            "--candidate-percent",
            "65",
            at=started_at + 100,
        )
        parsed: object = json.loads(calibration_text)  # pyright: ignore[reportAny]
        calibration = cast(dict[str, object], parsed)
        self.assertEqual(calibration["sample_count"], 5)
        self.assertEqual(calibration["suggested_percent"], 25)
        self.assertEqual(calibration["apply_suggestion"], True)

        header = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "80",
            "--project-percent",
            "80",
            "--phase-raw-percent",
            "65",
            "--phase-percent",
            "25",
            "--cap-stage",
            "open_findings",
            "--activity",
            "correcting retry recovery",
            at=started_at + 100,
        )
        self.assertEqual(
            self.table_rows(header, SUMMARY_HEADER)[:2],
            [
                ["Project", "80", "00:01:40", "—", "", "—", "—"],
                ["Phase 3", "25", "00:01:40", "today 05:40", "",
                 "today 05:36 (-00:03)", "today 05:46 (+00:06)"],
            ],
        )
        self.assertIn("▸ **Fix 2 - correcting retry recovery**", header)
        self.assertEqual(header.splitlines()[-1], "**now 1970-01-01 05:35:00**")

        _ = self.run_command(
            "calibrate",
            "--session-dir",
            str(session_dir),
            "--candidate-percent",
            "65",
            at=started_at + 160,
        )
        unchanged_header = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "80",
            "--project-percent",
            "80",
            "--phase-raw-percent",
            "65",
            "--phase-percent",
            "25",
            "--cap-stage",
            "open_findings",
            "--activity",
            "correcting retry recovery",
            at=started_at + 160,
        )
        self.assertIn(
            "| Project |  80 | 00:02:40 |           — | 00:01:00  |",
            unchanged_header,
        )
        self.assertIn(
            "| Phase 3 |  25 | 00:02:40 | today 05:44 | 00:01:00  |",
            unchanged_header,
        )

        _ = self.run_command(
            "calibrate",
            "--session-dir",
            str(session_dir),
            "--candidate-percent",
            "65",
            at=started_at + 180,
        )
        independently_changed = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "85",
            "--project-percent",
            "85",
            "--phase-raw-percent",
            "65",
            "--phase-percent",
            "25",
            "--cap-stage",
            "open_findings",
            "--activity",
            "correcting retry recovery",
            at=started_at + 180,
        )
        self.assertIn(
            "| Project |  85 | 00:03:00 |           — |           |",
            independently_changed,
        )
        self.assertIn(
            "| Phase 3 |  25 | 00:03:00 | today 05:45 | 00:01:20  |",
            independently_changed,
        )

        history_file = self.history_dir / "runs" / "current.jsonl"
        history_text = history_file.read_text(encoding="utf-8")
        self.assertIn('"model":"gpt-main"', history_text)
        self.assertIn('"model":"gpt-called"', history_text)
        self.assertIn('"raw_percent":65', history_text)
        self.assertIn('"percent":25', history_text)
        self.assertIn('"project_percent":80', history_text)
        self.assertIn('"phase_percent":25', history_text)
        self.assertIn('"decision_source":"calibrated"', history_text)
        self.assertIn('"suggested_percent":25', history_text)
        self.assertIn('"historical_bias_percentage_points":40.0', history_text)

        _ = self.run_command(
            "finish-pass",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=started_at + 200,
        )
        _ = self.run_command(
            "finish-phase",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=started_at + 400,
        )
        _ = self.run_command(
            "finish-run",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=started_at + 410,
        )
        aggregate_text = self.run_command("aggregate", "--percent", "65", at=30_000)
        aggregate_parsed: object = json.loads(aggregate_text)  # pyright: ignore[reportAny]
        aggregate = cast(dict[str, object], aggregate_parsed)
        groups = cast(list[object], aggregate["groups"])
        group = cast(dict[str, object], groups[0])
        self.assertEqual(group["sample_count"], 6)
        decision_counts = cast(dict[str, object], group["decision_source_counts"])
        self.assertEqual(decision_counts["raw"], 5)
        self.assertEqual(decision_counts["calibrated"], 1)

    def test_legacy_progress_preserves_its_layout_and_only_adds_tables_on_request(self) -> None:
        started_at = 20_000
        session_dir = self.start_run("legacy", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        for tables in (False, True):
            with self.subTest(tables=tables):
                report = self.run_command(
                    "progress", *(["--tables"] if tables else []),
                    "--session-dir", str(session_dir), "--raw-percent", "20", "--percent", "20",
                    "--activity", "correcting retry recovery", at=started_at + 100,
                )
                expected = [
                    "**bevy_hana_rubric - feature/rubric**",
                    "**Phase 3: Retry handling - elapsed 00:01:40**",
                    "ETA unavailable",
                    "**Fix 2 - correcting retry recovery - elapsed 00:01:30**",
                    "**20% complete**",
                    "**Total elapsed 00:01:40**",
                ]
                self.assertEqual(report.splitlines()[:6], expected)
                self.assertEqual(report.splitlines()[-1],
                                 "**now 1970-01-01 05:35:00**")
                if tables:
                    self.assertEqual(self.table_rows(report, SUMMARY_HEADER)[1][:3],
                                     ["Phase 3", "20", "00:01:40"])
                    self.assertEqual(
                        self.table_rows(report, ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"]),
                        [["Fix 2", "05:33:30", "1m", "fix 1m running", "-", "running"]],
                    )
                else:
                    self.assertEqual(report.splitlines(), [
                        *expected, "**now 1970-01-01 05:35:00**",
                    ])

    def test_ad_hoc_run_reuses_plan_project_time_for_the_same_worktree_branch(
        self,
    ) -> None:
        planned_start = 1_000
        planned_session = self.start_run("planned", planned_start)
        _ = self.run_command(
            "finish-run",
            "--session-dir",
            str(planned_session),
            "--status",
            "stopped",
            at=1_100,
        )

        ad_hoc_start = 100_000
        ad_hoc_session = self.root / "ad-hoc"
        ad_hoc_session.mkdir()
        _ = self.run_command(
            "start-run",
            "--session-dir",
            str(ad_hoc_session),
            "--working-dir",
            str(self.working_dir),
            "--main-family",
            "codex",
            "--main-model",
            "gpt-main",
            "--main-effort",
            "xhigh",
            "--main-session-id",
            "main-ad-hoc",
            at=ad_hoc_start,
        )
        state_text = (ad_hoc_session / "progress_history_state.json").read_text(
            encoding="utf-8"
        )
        state_object: object = json.loads(state_text)  # pyright: ignore[reportAny]
        state = cast(dict[str, object], state_object)
        self.assertEqual(state["project_started_at"], float(planned_start))
        self.assertEqual(state["project_start_source"], "history_plan_field")
        self.assertEqual(state["plan_doc"], "")
        self.assertEqual(
            state["project_plan_doc"],
            "docs/planned.md",
        )

        del state["project_start_source"]
        del state["project_plan_doc"]
        state["project_started_at"] = float(ad_hoc_start)
        _ = (ad_hoc_session / "progress_history_state.json").write_text(
            json.dumps(state),
            encoding="utf-8",
        )

        self.start_phase_and_pass(ad_hoc_session, ad_hoc_start)
        header = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(ad_hoc_session),
            "--project-raw-percent",
            "40",
            "--project-percent",
            "40",
            "--phase-raw-percent",
            "10",
            "--phase-percent",
            "10",
            "--cap-stage",
            "implementation",
            "--activity",
            "implementing",
            at=ad_hoc_start + 10,
        )
        self.assertIn("| Project |  40 | 1 day 03:30:10 ", header)
        self.assertIn("| Phase 3 |  10 |       00:00:10 |", header)

    def test_a_finished_phase_is_refused(self) -> None:
        """With no active phase there is nothing to report."""
        started_at = 20_000
        report_at = started_at + 100
        session_dir = self.start_run("refused-phase", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        _ = self.run_command(
            "finish-phase",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=started_at + 60,
        )
        result = self.run_failing_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--activity",
            "implementing",
            at=report_at,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No active phase to report: phase completed.", result.stderr)
        self.assertIn("say nothing about whether the workers are alive", result.stderr)

    def test_a_closed_phase_with_a_running_activity_reports_its_last_tables(
        self,
    ) -> None:
        started_at = 20_000
        session_dir = self.start_run("closed-phase-progress", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        _ = self.run_progress(session_dir, at=started_at + 100)
        self.close_the_only_pass(session_dir, at=started_at + 200)
        _ = self.run_command(
            "finish-phase",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=started_at + 300,
        )
        _ = self.run_command(
            "start-activity",
            "--session-dir",
            str(session_dir),
            "--label",
            "shrink",
            "--activity",
            "recording the as-built phase",
            at=started_at + 310,
        )
        calibration_text = self.run_command(
            "calibrate",
            "--session-dir",
            str(session_dir),
            "--candidate-percent",
            "65",
            at=started_at + 320,
        )
        parsed: object = json.loads(calibration_text)  # pyright: ignore[reportAny]
        calibration = cast(dict[str, object], parsed)
        self.assertEqual(calibration["candidate_percent"], 65)

        history = self.history_dir / "runs" / "closed-phase-progress.jsonl"
        state_path = session_dir / "progress_history_state.json"
        events_before = history.read_text(encoding="utf-8")
        state_before = state_path.read_text(encoding="utf-8")
        report = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "99",
            "--project-percent",
            "99",
            "--phase-raw-percent",
            "99",
            "--phase-percent",
            "99",
            "--cap-stage",
            "complete",
            "--activity",
            "this report argument must be ignored",
            at=started_at + 400,
        )

        self.assertEqual(
            report.splitlines()[:3],
            [
                "**bevy_hana_rubric - feature/rubric**",
                "",
                "*Percentages and clocks as of 05:35:00, the last progress report.*",
            ],
        )
        self.assertEqual(
            [row[:3] for row in self.table_rows(report, SUMMARY_HEADER)[:2]],
            [["Project", "40", "00:01:40"], ["Phase 3", "30", "00:01:40"]],
        )
        rounds = self.table_rows(
            report,
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        self.assertEqual([row[0] for row in rounds], ["Fix 2", "shrink"])
        self.assertEqual(rounds[-1][-1], "running")
        self.assertIn("recording the as-built phase", report)
        self.assertNotIn("this report argument must be ignored", report)
        self.assertNotIn("No pass or activity is open.", report)
        self.assertEqual(
            report.splitlines()[-1],
            "**now 1970-01-01 05:40:00**",
        )
        self.assertEqual(history.read_text(encoding="utf-8"), events_before)
        self.assertEqual(state_path.read_text(encoding="utf-8"), state_before)
        progress_events = [
            event
            for event in self.read_events("closed-phase-progress")
            if event.get("event_type") == "progress_reported"
        ]
        self.assertEqual(len(progress_events), 1)
        state = self.read_state(session_dir)
        self.assertEqual(cast(dict[str, object], state["phase"])["pending_calibration"], calibration)

    def test_a_closed_phase_with_a_finished_activity_has_no_active_report(
        self,
    ) -> None:
        started_at = 21_000
        session_dir = self.start_run("closed-finished-activity", started_at)
        self.start_phase(session_dir, started_at + 10)
        _ = self.run_command(
            "finish-phase",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=started_at + 100,
        )
        _ = self.run_command(
            "start-activity",
            "--session-dir",
            str(session_dir),
            "--label",
            "shrink",
            "--activity",
            "recording the as-built phase",
            at=started_at + 110,
        )
        _ = self.run_command(
            "finish-activity",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            "--result",
            "pass",
            at=started_at + 140,
        )

        result = self.run_failing_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--activity",
            "reporting after shrink",
            at=started_at + 150,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No active phase to report: phase completed.", result.stderr)

    def test_an_active_phase_tables_report_keeps_its_clocks_and_rounds(self) -> None:
        started_at = 20_000
        session_dir = self.start_run("active-phase-output", started_at)
        self.start_phase_and_pass(session_dir, started_at)

        report = self.run_progress(session_dir, at=started_at + 100)

        self.assertEqual(report.splitlines()[0], "**bevy_hana_rubric - feature/rubric**")
        self.assertEqual(
            [row[:3] for row in self.table_rows(report, SUMMARY_HEADER)[:2]],
            [["Project", "40", "00:01:40"], ["Phase 3", "30", "00:01:40"]],
        )
        self.assertEqual(
            self.table_rows(report, ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"]),
            [["Fix 2", "05:33:30", "1m", "fix 1m running", "-", "running"]],
        )
        self.assertIn("▸ **Fix 2 - implementing**", report)
        self.assertEqual(report.splitlines()[-1], "**now 1970-01-01 05:35:00**")

    def test_activity_start_on_a_closed_phase_requires_no_open_phases(self) -> None:
        session = self.start_run("closed-activity-with-open-phase", 1000)
        self.start_numbered_phase(session, "6", 1010)
        self.start_numbered_phase(session, "7", 1020)
        self.finish_numbered_phase(session, 1030, "--phase-id", "6")
        before = self.read_state(session)

        result = self.run_failing_command("start-activity", "--session-dir", str(session),
            "--phase-id", "6", "--label", "Check", "--activity", "Check the closed phase", at=1040)

        self.assertEqual(result.returncode, 1)
        self.assertIn("Phase 6 is not open", result.stderr)
        self.assertEqual(self.read_state(session), before)
        self.assertEqual(self.phase_events(session.name, "activity_started"), [])
        self.finish_numbered_phase(session, 1050, "--phase-id", "7")

    def test_an_activity_after_a_closed_phase_keeps_the_phase_record(self) -> None:
        started_at = 21_000
        session_dir = self.start_run("closed-phase-activity", started_at)
        self.start_phase(session_dir, started_at + 10)
        _ = self.run_command(
            "finish-phase",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=started_at + 100,
        )
        phase_before = cast(dict[str, object], self.read_state(session_dir)["phase"])
        phase_instance_id = cast(str, phase_before["instance_id"])

        _ = self.run_command(
            "start-activity",
            "--session-dir",
            str(session_dir),
            "--label",
            "Shrink",
            "--activity",
            "recording the as-built phase",
            at=started_at + 110,
        )
        _ = self.run_command(
            "finish-activity",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            "--result",
            "pass",
            at=started_at + 140,
        )

        phase_after = cast(dict[str, object], self.read_state(session_dir)["phase"])
        self.assertEqual({key: value for key, value in phase_after.items() if key != "activity"}, phase_before)
        self.assertEqual(phase_after["status"], "completed")
        self.assertEqual(phase_after["finished_at"], float(started_at + 100))
        phase_finished_events = [
            event
            for event in self.read_events("closed-phase-activity")
            if event.get("event_type") == "phase_finished"
        ]
        self.assertEqual(len(phase_finished_events), 1)
        self.assertEqual(phase_finished_events[0].get("phase_elapsed_seconds"), 90)
        activity_events = [
            event
            for event in self.read_events("closed-phase-activity")
            if event.get("event_type") in {"activity_started", "activity_finished"}
        ]
        self.assertEqual(
            [event.get("event_type") for event in activity_events],
            ["activity_started", "activity_finished"],
        )
        self.assertEqual(
            {event.get("phase_instance_id") for event in activity_events},
            {phase_instance_id},
        )
        self.assertEqual(activity_events[-1].get("status"), "completed")
        self.assertEqual(activity_events[-1].get("activity_result"), "pass")
        self.assertEqual(activity_events[-1].get("activity_elapsed_seconds"), 30)

    def test_repeating_finish_phase_keeps_a_closed_phase_activity_open(self) -> None:
        started_at = 21_500
        session_dir = self.start_run("repeated-phase-finish", started_at)
        self.start_phase(session_dir, started_at + 10)
        _ = self.run_command(
            "finish-phase",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=started_at + 100,
        )
        phase_before = cast(dict[str, object], self.read_state(session_dir)["phase"])
        _ = self.run_command(
            "start-activity",
            "--session-dir",
            str(session_dir),
            "--label",
            "Shrink",
            "--activity",
            "recording the as-built phase",
            at=started_at + 110,
        )
        _ = self.run_command(
            "finish-phase",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=started_at + 120,
        )
        phase_after = cast(dict[str, object], self.read_state(session_dir)["phase"])
        self.assertEqual(phase_after["status"], phase_before["status"])
        self.assertEqual(phase_after["finished_at"], phase_before["finished_at"])
        _ = self.run_command(
            "finish-activity",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            "--result",
            "pass",
            at=started_at + 150,
        )

        events = self.read_events("repeated-phase-finish")
        phase_finished_events = [
            event for event in events if event.get("event_type") == "phase_finished"
        ]
        self.assertEqual(len(phase_finished_events), 1)
        activity_finished_events = [
            event for event in events if event.get("event_type") == "activity_finished"
        ]
        self.assertEqual(len(activity_finished_events), 1)
        self.assertEqual(activity_finished_events[0].get("status"), "completed")
        self.assertEqual(activity_finished_events[0].get("activity_result"), "pass")
        self.assertEqual(
            activity_finished_events[0].get("activity_elapsed_seconds"), 40
        )

    def test_start_activity_distinguishes_missing_phase_from_finished_run(self) -> None:
        stale_run = self.start_run("stale-local-pointer", 20_000, staff_owned=True)
        record = staff.initial_snapshot()
        stale = replace(record, rows=tuple(replace(row, run=staff.NoRun()) for row in record.rows))
        with patch.object(staff, "local_snapshot", return_value=stale):
            _ = self.run_command("finish-run", "--session-dir", str(stale_run),
                                 "--status", "completed", at=20_030)
        self.assertEqual(self.read_state(stale_run).get("status"), "completed")
        self.assertEqual(self.read_events(stale_run.name)[-1]["event_type"], "run_finished")

        run = self.start_run("pointer-without-outcome", 21_000, unit_owned=True)
        self.start_phase(run, 21_010)
        state = self.read_state(run)
        _ = state.pop("status", None)
        _ = (run / unit_runs.STATE_FILE).write_text(json.dumps(state))
        owner = unit_runs.run_owner(state, staff.snapshot())
        assert isinstance(owner, staff.StaffRow)
        _ = staff.set_run(owner.id, staff.OpenRun(run))
        _ = self.run_command("start-activity", "--session-dir", str(run), "--label", "Check",
                             "--activity", "check the pointer", at=21_020)
        _ = self.run_command("finish-run", "--session-dir", str(run), "--status", "completed", at=21_030)
        self.assertEqual(self.read_state(run)["status"], "completed")
        self.assertIn("finished_at", self.read_state(run))
        self.assertEqual(self.read_events(run.name)[-1]["event_type"], "run_finished")
        self.assertIsNone(unit_runs.open_run(owner.current_session))

        started_at = 22_000
        no_phase = self.start_run("activity-without-phase", started_at)
        refused = self.run_failing_command(
            "start-activity",
            "--session-dir",
            str(no_phase),
            "--label",
            "Verification",
            "--activity",
            "running checks",
            at=started_at + 10,
        )
        self.assertEqual(refused.returncode, 1)
        self.assertIn("Start a phase before starting an activity", refused.stderr)

        finished = self.start_run("activity-after-run", started_at + 100)
        self.start_phase(finished, started_at + 110)
        _ = self.run_command(
            "finish-phase",
            "--session-dir",
            str(finished),
            "--status",
            "completed",
            at=started_at + 120,
        )
        _ = self.run_command(
            "finish-run",
            "--session-dir",
            str(finished),
            "--status",
            "completed",
            at=started_at + 130,
        )
        refused = self.run_failing_command(
            "start-activity",
            "--session-dir",
            str(finished),
            "--label",
            "Verification",
            "--activity",
            "running checks",
            at=started_at + 140,
        )
        self.assertEqual(refused.returncode, 1)
        self.assertIn("run is finished", refused.stderr.lower())

    def test_a_closed_phase_activity_is_interrupted_by_the_next_phase_or_run_end(
        self,
    ) -> None:
        for index, ending in enumerate(("next phase", "run end")):
            with self.subTest(ending=ending):
                started_at = 23_000 + index * 1_000
                name = f"closed-activity-{index}"
                session_dir = self.start_run(name, started_at)
                self.start_phase(session_dir, started_at + 10)
                phase = recorder_state.open_phases(self.read_state(session_dir))[-1]
                phase_instance_id = cast(str, phase["instance_id"])
                _ = self.run_command(
                    "finish-phase",
                    "--session-dir",
                    str(session_dir),
                    "--status",
                    "completed",
                    at=started_at + 100,
                )
                _ = self.run_command(
                    "start-activity",
                    "--session-dir",
                    str(session_dir),
                    "--label",
                    "Shrink",
                    "--activity",
                    "recording the completed phase",
                    at=started_at + 110,
                )
                if ending == "next phase":
                    _ = self.run_command(
                        "start-phase",
                        "--session-dir",
                        str(session_dir),
                        "--phase-id",
                        "4",
                        "--phase-title",
                        "Final checks",
                        at=started_at + 140,
                    )
                else:
                    _ = self.run_command(
                        "finish-run",
                        "--session-dir",
                        str(session_dir),
                        "--status",
                        "completed",
                        at=started_at + 140,
                    )

                finished_events = [
                    event
                    for event in self.read_events(name)
                    if event.get("event_type") == "activity_finished"
                ]
                self.assertEqual(len(finished_events), 1)
                self.assertEqual(
                    finished_events[0].get("phase_instance_id"), phase_instance_id
                )
                self.assertEqual(finished_events[0].get("status"), "interrupted")
                self.assertEqual(finished_events[0].get("activity_result"), "")
                self.assertEqual(
                    finished_events[0].get("activity_elapsed_seconds"), 30
                )

    def close_the_only_pass(self, session_dir: Path, at: int) -> None:
        """Finish the pass `start_phase_and_pass` opened: reviews closed, no writer yet."""
        _ = self.run_command(
            "finish-pass", "--session-dir", str(session_dir), "--status", "completed", at=at
        )

    def test_a_phase_between_windows_reports_its_last_recorded_tables(self) -> None:
        """No window open is a moment inside the phase, not the end of the report."""
        started_at = 20_000
        session_dir = self.start_run("between-windows", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        _ = self.run_progress(session_dir, at=started_at + 100)
        self.close_the_only_pass(session_dir, at=started_at + 200)
        state_dir = self.root / "notifier"
        environment = os.environ.copy()
        environment["NOTIFIER_STATE_DIR"] = str(state_dir)
        environment["NOTIFIER_NOW_EPOCH"] = str(started_at)
        environment["TZ"] = "UTC"
        environment["USER_ZONE"] = "UTC"
        _ = subprocess.run(
            [
                "zsh",
                str(SCRIPT.parents[1] / "message" / "notifier.sh"),
                "new",
                f"unit-{session_dir.name}",
                "--to",
                "session:test-claude-session",
                "--every",
                "15",
                "--command",
                "/unit:report",
            ],
            check=True,
            capture_output=True,
            text=True,
            env=environment,
        )
        report_at = started_at + 400
        with patch.dict(
            os.environ,
            {"NOTIFIER_STATE_DIR": str(state_dir), "NOTIFIER_NOW_EPOCH": str(report_at)},
        ):
            # Percents the tick passes are neither required nor checked: the
            # report shows what was recorded, not what this call claims.
            report = self.run_command(
                "progress", "--tables",
                "--session-dir",
                str(session_dir),
                "--phase-raw-percent",
                "55",
                "--activity",
                "waiting on the repair writers",
                at=report_at,
            )
        lines = report.splitlines()
        self.assertEqual(
            lines[:3],
            [
                "**bevy_hana_rubric - feature/rubric**",
                "",
                "*Percentages and clocks as of 05:35:00, the last progress report.*",
            ],
        )
        summary = self.table_rows(report, SUMMARY_HEADER)
        # The rows the 05:35:00 report printed: its percents and its clocks.
        self.assertEqual(
            [row[:3] for row in summary[:2]],
            [["Project", "40", "00:01:40"], ["Phase 3", "30", "00:01:40"]],
        )
        rounds = self.table_rows(
            report, ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"]
        )
        self.assertEqual(
            [(row[0], row[3], row[5]) for row in rounds],
            [("Fix 2", "fix 3m done", "done")],
        )
        warning = lines[-2]
        self.assertTrue(warning.startswith("No pass or activity is open. "))
        self.assertIn("say nothing about whether the workers are alive", warning)
        self.assertGreater(lines.index(warning), lines.index(next(
            line for line in lines if line.startswith("| Fix 2 ")
        )))
        self.assertEqual(lines[-1], "**now 1970-01-01 05:40:00**")

    def test_a_phase_between_windows_prints_recorded_summary_without_tables_flag(self) -> None:
        started_at = 20_000
        session_dir = self.start_run("between-summary", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        _ = self.run_progress(session_dir, at=started_at + 100)
        self.close_the_only_pass(session_dir, at=started_at + 200)

        report = self.run_command(
            "progress", "--session-dir", str(session_dir),
            "--activity", "waiting on the repair writers", at=started_at + 400,
        )

        self.assertIn("as of 05:35:00, the last progress report", report)
        self.assertIn("No pass or activity is open.", report)
        self.assertEqual(
            [row[:3] for row in self.table_rows(report, SUMMARY_HEADER)],
            [["Project", "40", "00:01:40"], ["Phase 3", "30", "00:01:40"]],
        )
        self.assertFalse(any(line.startswith("| Stage ") for line in report.splitlines()), report)
        self.assertFalse(any(line.startswith("Earlier:") for line in report.splitlines()), report)

    def test_a_phase_never_reported_still_prints_both_tables(self) -> None:
        """Before the first report the clocks read as of the phase start."""
        started_at = 20_000
        session_dir = self.start_run("never-reported", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        self.close_the_only_pass(session_dir, at=started_at + 200)
        report = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--activity",
            "waiting on the repair writers",
            at=started_at + 400,
        )
        self.assertIn(
            "*Percentages and clocks as of 05:33:20, the phase start, before any "
            + "progress report.*",
            report,
        )
        self.assertEqual(
            [row[:3] for row in self.table_rows(report, SUMMARY_HEADER)[:2]],
            [["Project", "0", "00:00:00"], ["Phase 3", "0", "00:00:00"]],
        )
        self.assertEqual(
            [
                row[0]
                for row in self.table_rows(
                    report, ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"]
                )
            ],
            ["Fix 2"],
        )

    def test_a_phase_with_no_window_yet_draws_a_row_saying_so(self) -> None:
        started_at = 20_000
        session_dir = self.start_run("no-window-yet", started_at)
        self.start_phase(session_dir, started_at)
        report = self.run_command(
            "progress", "--tables", "--session-dir", str(session_dir), "--activity", "starting", at=started_at + 60
        )
        self.assertEqual(
            self.table_rows(report, ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"]),
            [["-", "-", "-", "-", "-", "no stage yet"]],
        )

    def test_a_report_between_windows_records_nothing(self) -> None:
        """No event, no window: pass counts and convergence never see the call."""
        started_at = 20_000
        session_dir = self.start_run("records-nothing", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        _ = self.run_progress(session_dir, at=started_at + 100)
        self.close_the_only_pass(session_dir, at=started_at + 200)
        history = self.history_dir / "runs" / "records-nothing.jsonl"
        state_path = session_dir / "progress_history_state.json"
        events_before = history.read_text(encoding="utf-8")
        state_before = state_path.read_text(encoding="utf-8")
        _ = self.run_progress(session_dir, at=started_at + 400)
        self.assertEqual(history.read_text(encoding="utf-8"), events_before)
        self.assertEqual(state_path.read_text(encoding="utf-8"), state_before)
        self.assertEqual(
            {str(record["status"]) for record in self.pass_slots(session_dir).values()},
            {"completed"},
        )

    def report_phase_percent(self, session_dir: Path, percent: int, at: int) -> None:
        _ = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "40",
            "--project-percent",
            "40",
            "--phase-raw-percent",
            str(percent),
            "--phase-percent",
            str(percent),
            "--cap-stage",
            "implementation",
            "--activity",
            "implementing",
            at=at,
        )

    def test_a_report_between_windows_names_the_eta_day_from_now(self) -> None:
        """Recorded 23:30 on the 3rd, read at 03:00 on the 4th: 00:40 is today."""
        recorded_at = 2 * 86_400 + 23 * 3_600 + 1_800
        session_dir = self.start_run("past-midnight", recorded_at - 1_800)
        self.start_phase_and_pass(session_dir, recorded_at - 1_800)
        self.report_phase_percent(session_dir, 30, at=recorded_at)
        self.close_the_only_pass(session_dir, at=recorded_at + 60)
        report = self.run_progress(session_dir, at=3 * 86_400 + 3 * 3_600)
        self.assertIn("as of 1970-01-03 23:30:00, the last progress report", report)
        phase_row = self.table_rows(report, SUMMARY_HEADER)[1]
        self.assertEqual(phase_row[:4], ["Phase 3", "30", "00:30:00", "today 00:40"])
        self.assertTrue(phase_row[5].startswith("today "))
        self.assertTrue(phase_row[6].startswith("today "))

    def test_a_report_between_windows_reads_the_latest_report_of_the_phase(self) -> None:
        started_at = 20_000
        session_dir = self.start_run("latest-report", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        self.report_phase_percent(session_dir, 20, at=started_at + 100)
        self.report_phase_percent(session_dir, 50, at=started_at + 150)
        self.close_the_only_pass(session_dir, at=started_at + 200)
        report = self.run_progress(session_dir, at=started_at + 400)
        self.assertIn("as of 05:35:50, the last progress report", report)
        self.assertEqual(self.table_rows(report, SUMMARY_HEADER)[1][:2], ["Phase 3", "50"])

    def test_a_report_between_windows_ignores_an_earlier_phase(self) -> None:
        started_at = 20_000
        session_dir = self.start_run("earlier-phase", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        self.report_phase_percent(session_dir, 30, at=started_at + 100)
        self.close_the_only_pass(session_dir, at=started_at + 200)
        _ = self.run_command(
            "finish-phase", "--session-dir", str(session_dir), "--status", "completed",
            at=started_at + 300,
        )
        _ = self.run_command(
            "start-phase", "--session-dir", str(session_dir), "--phase-id", "4",
            "--phase-title", "Next phase", at=started_at + 400,
        )
        report = self.run_progress(session_dir, at=started_at + 500)
        self.assertIn("the phase start, before any progress report", report)
        self.assertEqual(self.table_rows(report, SUMMARY_HEADER)[1][:2], ["Phase 4", "0"])

    def test_a_run_with_no_phase_is_refused(self) -> None:
        session_dir = self.start_run("no-phase", 20_000)
        result = self.run_failing_command(
            "progress", "--tables", "--session-dir", str(session_dir), "--activity", "idle", at=20_100
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No active phase to report: phase missing.", result.stderr)

    def run_progress(self, session_dir: Path, at: int) -> str:
        return self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "40",
            "--project-percent",
            "40",
            "--phase-raw-percent",
            "30",
            "--phase-percent",
            "30",
            "--cap-stage",
            "implementation",
            "--activity",
            "implementing",
            at=at,
        )

    def test_start_run_saves_an_outside_plan_only_if_the_file_exists(self) -> None:
        unit = recorded_unit("Example", "unit-a", self.working_dir,
                             self.root / "example-production.md", plan="docs/old.md")
        plan = self.root / "outside.md"
        arguments = ("start-run", "--session-dir", str(unit_runs.RUN_ROOT / "outside-plan"),
                     "--working-dir", str(self.working_dir), "--plan-doc", str(plan),
                     "--main-family", "codex", "--main-model", "gpt-main", "--main-effort", "xhigh",
                     "--main-session-id", str(unit.current_session))
        refused = self.run_failing_command(*arguments, at=1_700_000_000)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(str(plan), refused.stderr)
        target = self.root / "target.md"
        _ = target.write_text("# Outside plan\n\n## Delegation Context\n\n- **Project:** Example\n")
        plan.symlink_to(target)
        relative = tuple(os.path.relpath(plan, self.working_dir) if arg == str(plan) else arg for arg in arguments)
        refused = self.run_failing_command(*relative, at=1_700_000_001)
        self.assertIn("inside the working directory", refused.stderr)
        _ = self.run_command(*arguments, at=1_700_000_001)
        state = self.read_state(unit_runs.RUN_ROOT / "outside-plan")
        self.assertEqual(state["project_plan_doc"], str(target.resolve()))
        config = unit_config.read(self.working_dir)
        assert isinstance(config, unit_config.UnitConfig)
        self.assertEqual(config.plan, unit_config.PlanFile(plan))
        plan.unlink()
        refused = self.run_failing_command(*arguments, at=1_700_000_002)
        self.assertIn(f"Missing plan file: {plan}", refused.stderr)

    def test_start_run_reuses_a_relative_outside_plan_for_a_run_without_a_unit(self) -> None:
        plan = self.root / "outside.md"
        _ = plan.write_text("# Outside plan\n\n## Delegation Context\n\n- **Project:** Example\n")
        session_dir = self.root / "run-without-unit"
        for at in (1_700_000_000, 1_700_000_001):
            _ = self.run_command(
                "start-run", "--session-dir", str(session_dir), "--working-dir", str(self.working_dir),
                "--plan-doc", os.path.relpath(plan, self.working_dir),
                "--main-family", "codex", "--main-model", "gpt-main", "--main-effort", "xhigh", at=at)
        self.assertEqual(self.read_state(session_dir)["project_plan_doc"], str(plan.resolve()))

    def test_start_run_assigns_its_plan_to_the_registered_unit(self) -> None:
        unit = recorded_unit("Example", "unit-a", self.working_dir,
                             self.root / "example-production.md", plan="docs/old.md")
        original = unit_config.read(self.working_dir)
        assert isinstance(original, unit_config.UnitConfig)
        session_dir = unit_runs.RUN_ROOT / "new-plan"
        plan = self.working_dir / "docs/new.md"
        plan.parent.mkdir()
        _ = plan.write_text(
            "# New plan\n\n## Delegation Context\n\n- **Project:** Example\n",
            encoding="utf-8",
        )
        before = staff.snapshot()
        _ = self.run_command(
            "start-run", "--session-dir", str(session_dir),
            "--working-dir", str(self.working_dir), "--plan-doc", str(plan),
            "--main-family", "codex", "--main-model", "gpt-main", "--main-effort", "xhigh",
            "--main-session-id", str(unit.current_session), at=1_700_000_000)
        configuration = session_staff.RowResolver(staff.snapshot()).unit_config(unit)
        state = self.read_state(session_dir)
        self.assertEqual(state["owner_staff_id"], unit.id)
        self.assertNotIn("production", state)
        self.assertNotIn("unit", state)
        assert isinstance(configuration, unit_config.UnitConfig)
        self.assertEqual(configuration.plan, unit_config.PlanFile(Path("docs/new.md")))
        self.assertEqual((configuration.port, configuration.responsibilities),
                         (original.port, original.responsibilities))
        expected = replace(before, rows=tuple(replace(row, run=staff.OpenRun(session_dir))
                                              if row.id == unit.id else row for row in before.rows))
        self.assertEqual(staff.snapshot(), expected)
        published_staff = (self.root / "staff.json").read_bytes()
        published = (self.working_dir / ".unit.toml").stat().st_mtime_ns
        _ = self.run_command(
            "start-run", "--session-dir", str(session_dir),
            "--working-dir", str(self.working_dir), "--plan-doc", str(plan),
            "--main-family", "codex", "--main-model", "gpt-main", "--main-effort", "xhigh",
            "--main-session-id", str(unit.current_session), at=1_700_000_001)
        self.assertEqual((self.working_dir / ".unit.toml").stat().st_mtime_ns, published)
        self.assertEqual((self.root / "staff.json").read_bytes(), published_staff)
        # A second run of the same director, such as an Astra review folder, keeps the active run.
        helper = self.root / "astra-review"
        _ = self.run_command(
            "start-run", "--session-dir", str(helper), "--working-dir", str(self.working_dir),
            "--main-family", "codex", "--main-model", "gpt-main", "--main-effort", "xhigh",
            "--main-session-id", str(unit.current_session), at=1_700_000_002)
        _ = self.run_command("finish-run", "--session-dir", str(helper), "--status", "completed",
                             at=1_700_000_003)
        self.assertEqual(self.read_state(helper)["owner_staff_id"], unit.id)
        self.assertEqual(unit_runs.open_run(unit.current_session), session_dir)
        # A reused run takes the plan that its next start-run names.
        other = self.working_dir / "docs/other.md"
        _ = other.write_text("# Other plan\n\n## Delegation Context\n\n- **Project:** Example\n", encoding="utf-8")
        _ = self.run_command(
            "start-run", "--session-dir", str(session_dir),
            "--working-dir", str(self.working_dir), "--plan-doc", str(other),
            "--main-family", "codex", "--main-model", "gpt-main", "--main-effort", "xhigh",
            "--main-session-id", str(unit.current_session), at=1_700_000_004)
        self.assertEqual(self.read_state(session_dir)["project_plan_doc"], "docs/other.md")
        changed = session_staff.RowResolver(staff.snapshot()).unit_config(unit)
        assert isinstance(changed, unit_config.UnitConfig)
        self.assertEqual(changed.plan, unit_config.PlanFile(Path("docs/other.md")))

    def test_start_run_persists_the_plan_git_time_without_an_agent_timestamp(
        self,
    ) -> None:
        plan_path = self.working_dir / "docs" / "derived.md"
        plan_path.parent.mkdir(exist_ok=True)
        _ = plan_path.write_text(
            "## Delegation Context\n\n- **Project:** Derived project\n",
            encoding="utf-8",
        )
        commit_time = 1_700_000_000
        commit_time_text = datetime.fromtimestamp(commit_time, UTC).isoformat()
        environment = os.environ.copy()
        environment["GIT_AUTHOR_DATE"] = commit_time_text
        environment["GIT_COMMITTER_DATE"] = commit_time_text
        _ = subprocess.run(
            ["git", "add", str(plan_path.relative_to(self.working_dir))],
            cwd=self.working_dir,
            check=True,
            capture_output=True,
            text=True,
        )
        _ = subprocess.run(
            [
                "git",
                "-c",
                "user.name=Plan Worker Test",
                "-c",
                "user.email=unit@example.invalid",
                "commit",
                "-m",
                "checkpoint(derived): phase 1",
            ],
            cwd=self.working_dir,
            check=True,
            capture_output=True,
            text=True,
            env=environment,
        )

        session_dir = self.root / "derived"
        session_dir.mkdir()
        _ = self.run_command(
            "start-run",
            "--session-dir",
            str(session_dir),
            "--working-dir",
            str(self.working_dir),
            "--plan-doc",
            str(plan_path.relative_to(self.working_dir)),
            "--main-family",
            "codex",
            "--main-model",
            "gpt-main",
            "--main-effort",
            "xhigh",
            "--main-session-id",
            "main-derived",
            at=commit_time + 1_000,
        )

        state_text = (session_dir / "progress_history_state.json").read_text(
            encoding="utf-8"
        )
        state_object: object = json.loads(state_text)  # pyright: ignore[reportAny]
        state = cast(dict[str, object], state_object)
        self.assertEqual(state["project_started_at"], float(commit_time))
        self.assertEqual(state["project_start_source"], "plan_first_checkpoint")
        persisted_text = plan_path.read_text(encoding="utf-8")
        persisted_value = persisted_text.split(
            "- **Project started:** ",
            maxsplit=1,
        )[1].strip()
        self.assertEqual(
            datetime.fromisoformat(persisted_value).timestamp(),
            commit_time,
        )

    def test_long_elapsed_times_split_days_from_clock_hours(self) -> None:
        started_at = 30_000
        session_dir = self.start_run("long-duration", started_at)
        self.start_phase_and_pass(session_dir, started_at)

        first = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--raw-percent",
            "20",
            "--percent",
            "20",
            "--activity",
            "implementing",
            at=started_at + 90_061,
        )
        self.assertIn("elapsed 1 day 01:01:01", first)

        second = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--raw-percent",
            "20",
            "--percent",
            "20",
            "--activity",
            "implementing",
            at=started_at + 176_461,
        )
        self.assertIn("elapsed 2 days 01:01:01", second)
        self.assertIn("unchanged for 1 day 00:00:00", second)

    def test_cap_stage_clamps_optimistic_estimates(self) -> None:
        started_at = 40_000
        session_dir = self.start_run("capped", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        header = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "100",
            "--project-percent",
            "100",
            "--phase-raw-percent",
            "99",
            "--phase-percent",
            "99",
            "--activity",
            "waiting on the closure review",
            "--cap-stage",
            "open_findings",
            at=started_at + 100,
        )
        self.assertIn("| Phase 3 |  90 |", header)
        self.assertIn("| Project |  99 |", header)
        self.assertNotIn("| Phase 3 | 100 |", header)
        self.assertNotIn("| Project | 100 |", header)

        history_text = (self.history_dir / "runs" / "capped.jsonl").read_text(encoding="utf-8")
        self.assertIn('"cap_stage":"open_findings"', history_text)
        self.assertIn('"phase_uncapped_percent":99', history_text)
        self.assertIn('"phase_percent_capped_by":"open_findings"', history_text)
        self.assertIn('"project_uncapped_percent":100', history_text)

    def test_dual_layout_progress_requires_a_cap_stage(self) -> None:
        started_at = 50_000
        session_dir = self.start_run("uncapped", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        result = self.run_failing_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "40",
            "--project-percent",
            "40",
            "--phase-raw-percent",
            "40",
            "--phase-percent",
            "40",
            "--activity",
            "implementing",
            at=started_at + 60,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--cap-stage is required", result.stderr)

    def contract_fixture(self) -> tuple[Path, Path, str]:
        deployed = self.root / ".claude"
        direct = deployed / "commands/unit/direct.md"
        direct.parent.mkdir(parents=True)
        step = deployed / "docs/direct/phase_end.md"
        step.parent.mkdir(parents=True)
        _ = direct.write_text(
            "<TagReferenceContract>\n| Contract | File | Moment |\n| --- | --- | --- |\n"
            + "| <PhaseEnd/> | `docs/direct/phase_end.md` | end |\n</TagReferenceContract>\n",
            encoding="utf-8",
        )
        _ = step.write_text("<PhaseEnd>\nFinish the phase.\n</PhaseEnd>\n", encoding="utf-8")
        for arguments in (
            ["git", "init", "-b", "main"],
            ["git", "add", "."],
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
             "-c", "commit.gpgsign=false", "commit", "-m", "Contract fixture"],
        ):
            _ = subprocess.run(arguments, cwd=deployed, check=True, capture_output=True, text=True)
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=deployed, check=True,
                              capture_output=True, text=True).stdout.strip()
        return direct, step, head

    def recorded_contracts(self, name: str) -> list[dict[str, object]]:
        events: list[dict[str, object]] = [json.loads(line) for line in
                                          (self.history_dir / "runs" / f"{name}.jsonl").read_text().splitlines()]
        return [cast(dict[str, object], event["contract_revision"]) for event in events
                if event["event_type"] in {"phase_started", "phase_finished"}]

    def test_phase_boundaries_record_main_head_and_clean_contract_bytes(self) -> None:
        direct, step, head = self.contract_fixture()
        session = self.start_run("exposure-clean", 1000)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "3",
                             "--phase-title", "Clean contract", at=1010)
        _ = self.run_command("finish-phase", "--session-dir", str(session), "--status", "completed", at=1060)
        records = self.recorded_contracts("exposure-clean")
        self.assertEqual(len(records), 2)
        for record in records:
            self.assertEqual(record["main_head"], {"state": "Recorded", "commit": head})
            self.assertEqual(record["direct_md"], {"state": "Recorded", "sha256": hashlib.sha256(direct.read_bytes()).hexdigest()})
            self.assertEqual(record["files"], {"docs/direct/phase_end.md":
                             {"state": "Recorded", "sha256": hashlib.sha256(step.read_bytes()).hexdigest()}})

    def test_finish_records_dirty_bytes_instead_of_reusing_start_or_git(self) -> None:
        direct, step, head = self.contract_fixture()
        old_direct = hashlib.sha256(direct.read_bytes()).hexdigest()
        old_step = hashlib.sha256(step.read_bytes()).hexdigest()
        session = self.start_run("exposure-dirty", 1000)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "3",
                             "--phase-title", "Dirty contract", at=1010)
        _ = direct.write_bytes(direct.read_bytes() + b"\nDirty route.\n")
        _ = step.write_bytes(b"<PhaseEnd>\nChanged on disk.\n</PhaseEnd>\n")
        _ = self.run_command("finish-phase", "--session-dir", str(session), "--status", "completed", at=1060)
        started, finished = self.recorded_contracts("exposure-dirty")
        self.assertEqual(started["direct_md"], {"state": "Recorded", "sha256": old_direct})
        self.assertEqual(started["files"], {"docs/direct/phase_end.md": {"state": "Recorded", "sha256": old_step}})
        self.assertEqual(finished["direct_md"], {"state": "Recorded", "sha256": hashlib.sha256(direct.read_bytes()).hexdigest()})
        self.assertEqual(finished["files"], {"docs/direct/phase_end.md":
                         {"state": "Recorded", "sha256": hashlib.sha256(step.read_bytes()).hexdigest()}})
        self.assertEqual(finished["main_head"], {"state": "Recorded", "commit": head})

    def test_missing_contract_file_is_a_named_state_at_each_boundary(self) -> None:
        direct, step, _ = self.contract_fixture()
        step.unlink()
        session = self.start_run("exposure-missing", 1000)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "3",
                             "--phase-title", "Missing contract", at=1010)
        direct.unlink()
        _ = self.run_command("finish-phase", "--session-dir", str(session), "--status", "completed", at=1060)
        started, finished = self.recorded_contracts("exposure-missing")
        files = cast(dict[str, dict[str, str]], started["files"])
        self.assertEqual(files["docs/direct/phase_end.md"]["state"], "Missing")
        self.assertIn("phase_end.md", files["docs/direct/phase_end.md"]["reason"])
        missing_direct = cast(dict[str, str], finished["direct_md"])
        self.assertEqual(missing_direct["state"], "Missing")
        self.assertIn("commands/unit/direct.md", missing_direct["reason"])
        self.assertNotIn("sha256", missing_direct)

    def test_old_phase_events_and_new_exposure_events_have_the_same_reader_boundaries(self) -> None:
        session = self.start_run("exposure-reader", 1000)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "3",
                             "--phase-title", "Reader compatibility", at=1010)
        _ = self.run_command("finish-phase", "--session-dir", str(session), "--status", "completed", at=1060)
        events: list[dict[str, object]] = [json.loads(line) for line in
                                          (self.history_dir / "runs" / "exposure-reader.jsonl").read_text().splitlines()]
        phases = load_phases(events)
        old = [{key: value for key, value in event.items() if key != "contract_revision"} for event in events]
        self.assertEqual(load_phases(old), phases)
        self.assertEqual((phases[0]["started_at"], phases[0]["finished_at"]), (1010, 1060))

    def fixture_commit(self, message: str) -> str:
        """Make an empty commit in the fixture working dir and return its full hash."""
        return commit_repository(self.working_dir, message, allow_empty=True)

    def covered_wait_phase(self, name: str, *, unit_owned: bool = False) -> Path:
        session = self.start_run(name, 1000, unit_owned=unit_owned)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "6",
                             "--phase-title", "Wait coverage", at=1010)
        return session

    def forwarded_supplier_wait(self, name: str, body: str = "The checkpoint is merged.", *,
                                open_phases: Literal[0, 1, 2] = 1,
                                showrunner_wait: bool = False, supplier: str = "uds:/supplier.sock") -> tuple[Path, Path, str]:
        session = (self.covered_wait_phase(name, unit_owned=showrunner_wait) if open_phases else
                   self.start_run(name, 1000, unit_owned=showrunner_wait))
        if open_phases == 2:
            _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "7",
                                 "--phase-title", "Concurrent work", at=1015)
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state"),
            "UNIT_NOW_EPOCH": "1020", "CLAUDE_PROBE_SESSION": "0", "UNIT_SYNC_WRITES": "0",
        }))
        postmaster = fixture_member("producer", name="postmaster", runtime_id=fixture_runtime_id("postmaster"))
        live_sessions: list[dict[str, object]] = [{
            "name": "postmaster", "sessionId": postmaster.current_session, "formerNames": [],
            "messagingSocketPath": "/fixture/postmaster/socket",
        }]
        if showrunner_wait:
            showrunner = fixture_member("showrunner", name="reservation")
            live_sessions.append({"name": showrunner.name, "sessionId": showrunner.current_session,
                                  "formerNames": [], "messagingSocketPath": "/supplier.sock"})
            supplier = "linus"
        _ = self.enterContext(patch.object(staff, "local_snapshot", return_value=staff.snapshot()))
        _ = self.enterContext(patch("scripts.message.sessions.live_sessions", return_value=live_sessions))
        declaration = f"Report sent.\n\n— blocked: waiting on {supplier} for the checkpoint"
        self.assertTrue(progress_history.record_turn_wait(session, "director", declaration))
        replies = self.root / "state/message/postmaster/replies"
        replies.mkdir(parents=True, exist_ok=True)
        record = replies / "1030000-2.json"
        _ = record.write_text(json.dumps({
            "at_ms": 1030000, "socket": "uds:/supplier.sock", "name": "renamed-supplier",
            "session_id": "supplier-session", "senders": ["another-director", "director"],
            "body": body, "targets": ["another-director", "director"],
        }))
        forward = f"renamed-supplier (answer to one of another-director, director): {body}\n\nTag: 1030000-9"
        prompt = ('<cross-session-message from="uds:/fixture/postmaster/socket" from-name="postmaster">'
                  + forward + "</cross-session-message>")
        os.environ["UNIT_NOW_EPOCH"] = "1030"
        return session, record, prompt

    def assert_forwarded_supplier_wait_stays_open(self, name: str, session: Path, prompt: str) -> None:
        before = self.read_events(name)
        marker = (session / "turn_wait.json").read_bytes()
        progress_history.finish_turn_wait(session, "director", source="PEER", prompt=prompt)
        self.assertEqual(self.read_events(name), before)
        self.assertEqual((session / "turn_wait.json").read_bytes(), marker)

    def test_a_pause_without_a_supplier_waits_and_leaves_active_phase_time(self) -> None:
        name = "pause-turn-wait"
        session = self.covered_wait_phase(name)
        self.enterContext(patch.dict(os.environ, {"UNIT_NOW_EPOCH": "1020", "CLAUDE_PROBE_SESSION": "0", "UNIT_SYNC_WRITES": "0"}))
        pause = "blocked: your pause of all hana work; the showrunner sends the resume word"
        self.assertTrue(progress_history.record_turn_wait(session, "director", pause))
        _ = self.run_command("finish-phase", "--session-dir", str(session), "--status", "completed", at=1100)
        events = self.read_events(name)
        wait = next(event for event in events if event.get("event_type") == "wait_started")
        # This run has no showrunner, so the pause waits on the user.
        self.assertEqual(wait["wait_kind"], "WaitingForUser")
        finished = next(event for event in events if event.get("event_type") == "phase_finished")
        self.assertEqual((finished["phase_elapsed_seconds"], finished["phase_active_seconds"]), (90, 10))

    def test_paused_seconds_count_overlapping_user_and_supplier_waits_once(self) -> None:
        def wait(kind: str, begin: float, end: float, instance: str = "phase") -> dict[str, object]:
            return {"event_type": "wait_finished", "wait_kind": kind, "phase_instance_id": instance,
                    "wait_started_epoch": begin, "wait_end": {"epoch": end}}
        waits: list[dict[str, object]] = [wait("WaitingForUser", 90, 130), wait("WaitingForSupplier", 120, 150),
                 {"event_type": "wait_started", "wait_kind": "WaitingForSupplier", "phase_instance_id": "phase",
                  "wait_started_epoch": 190},
                 wait("WaitingForMemoryOrSlot", 160, 180), wait("WaitingForUser", 100, 200, "other")]
        # Spans 100-150 and 190-200 lie in the phase; the memory wait and the other phase do not count.
        self.assertEqual(progress_history._paused_seconds(waits, "phase", 100, 200, 400), 60)  # pyright: ignore[reportPrivateUsage]

    def claude_notice(self, envelope: str) -> str:
        return (f"Another Claude session sent a message:\n{envelope}\n\n"
                + "This came from another Claude session — not typed by your user, ... permission laundering.")

    def relay_prompt(self, body: str, sender: str = "send.py in linus") -> str:
        return self.claude_notice(
            f'<cross-session-message from="uds:/run/user/1000/cc-socks/3379459.sock" from-name="relay/{sender}" from-mode="prompting">\n'
            + body + "\n</cross-session-message>")

    def assert_supplier_finished(self, name: str, session: Path, prompt: str, owner: str = "director") -> None:
        progress_history.finish_turn_wait(session, owner, source="PEER", prompt=prompt)
        started, finished = [event for event in self.read_events(name) if str(event["event_type"]).startswith("wait_")]
        self.assertEqual(finished["wait_id"], started["wait_id"])
        self.assertEqual(finished["wait_end"], {"state": "Finished", "at": finished["timestamp"], "epoch": 1030})
        self.assertFalse((session / "turn_wait.json").exists())

    def test_claude_relay_uses_the_native_sender(self) -> None:
        name = "claude-relay"
        session, _, _ = self.forwarded_supplier_wait(name, showrunner_wait=True)
        supplier = fixture_member("showrunner", name="reservation")
        other = fixture_member("producer", name="postmaster")
        body = (f"URGENT: linus to efficiency: List 2168: go. ...\nSender native id: session:{supplier.current_session}\n"
                + "Shown sender: linus · showrunner\nSent: 02:14 +07")
        wrong = body.replace(supplier.current_session, other.current_session)
        self.assert_forwarded_supplier_wait_stays_open(name, session, self.relay_prompt(wrong + "\n" + body))
        self.assert_forwarded_supplier_wait_stays_open(name, session, self.relay_prompt("linus · showrunner"))
        self.assert_supplier_finished(name, session, self.relay_prompt(body))

    def test_grouped_reply_uses_each_numbered_sender(self) -> None:
        name = "grouped-relay"
        session, _, _ = self.forwarded_supplier_wait(name, showrunner_wait=True)
        supplier = fixture_member("showrunner", name="reservation")
        body = ("Grouped messages\nSender native id: unavailable\nShown sender: send.py\nSent: 02:14 +07\n\n"
                + "1. linus\n   Sent: 02:12 +07\n   Sender native id: unavailable\n   Waiting.\n\n"
                + f"2. linus\n   Sent: 02:13 +07\n   Sender native id: session:{supplier.current_session}\n   Go.")
        self.assert_supplier_finished(name, session, self.relay_prompt(body, "send.py"))

    def test_kept_reply_uses_each_queued_sender(self) -> None:
        name = "kept-relay"
        session, _, _ = self.forwarded_supplier_wait(name, showrunner_wait=True)
        supplier = fixture_member("showrunner", name="reservation")
        body = ("2 kept messages\nSender native id: unavailable\nSent: 02:14 +07\n\n"
                + "Queued message 1 of 2, from other at 2026-12-05T02:11:00+07:00:\nSender native id: unavailable\nWait.\n\n"
                + "Queued message 2 of 2, from linus at 2026-12-05T02:12:00+07:00:\n"
                + f"Sender native id: session:{supplier.current_session}\nSent: 02:12 +07\nGo.")
        self.assert_supplier_finished(name, session, self.relay_prompt(body, "send.py"))

    def test_kept_reply_includes_a_queued_director_group(self) -> None:
        name = "kept-group"
        session, _, _ = self.forwarded_supplier_wait(name, showrunner_wait=True)
        supplier = fixture_member("showrunner", name="reservation")
        body = ("2 kept messages\nSender native id: unavailable\nSent: 02:14 +07\n\n"
                + "Queued message 1 of 2, from send.py at 2026-12-05T02:12:00+07:00:\n"
                + "Sender native id: unavailable\nSent: 02:12 +07\nGrouped messages\n\n"
                + "1. other\n   Sent: 02:10 +07\n   Sender native id: unavailable\n   Wait.\n\n"
                + f"2. linus\n   Sent: 02:11 +07\n   Sender native id: session:{supplier.current_session}\n   Go.\n\n"
                + "Queued message 2 of 2, from other at 2026-12-05T02:13:00+07:00:\n"
                + "Sender native id: unavailable\nSent: 02:13 +07\nMore news.")
        self.assert_supplier_finished(name, session, self.relay_prompt(body, "send.py"))

    def test_named_codex_supplier_uses_a_thread_id(self) -> None:
        name = "named-codex"
        supplier = fixture_member("showrunner", name="codex-director", backend=staff.CodexBackend(self.root / ".codex"))
        session, _, _ = self.forwarded_supplier_wait(name, supplier=supplier.name)
        body = f"Go.\nSender native id: codex:{supplier.current_session}\nSent: 02:14 +07"
        self.assert_supplier_finished(name, session, self.relay_prompt(body))

    def test_a_wait_on_a_codex_showrunner_or_member_names_the_supplier(self) -> None:
        name = "codex-showrunner-wait"
        session = self.covered_wait_phase(name, unit_owned=True)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state"),
                                                  "UNIT_NOW_EPOCH": "1020", "UNIT_SYNC_WRITES": "0"}))
        showrunner = fixture_member("showrunner", name="reservation")
        _ = staff.set_home(showrunner.id, staff.SessionHome(self.root / ".codex2"))
        aliases = ("showrunner:reservation", showrunner.id, f"session:{showrunner.current_session}")
        named = progress_history.NamedSupplier(f"codex:{showrunner.current_session}")
        with (patch("scripts.message.sessions.live_sessions", return_value=[]),
              patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("codex", (200,))) as read):
            self.assertTrue(progress_history.record_turn_wait(
                session, "director", "Report sent.\n\n— blocked: waiting on the showrunner for the checkpoint"))
            for alias in aliases:
                for observed, expected in (
                    (herdr.LiveConversation("codex", (200,)), named),
                    (herdr.UnknownConversation("not proved"), named),
                    (herdr.StoppedConversation(), progress_history.NoNamedSupplier("supplier's Codex thread does not run")),
                ):
                    with self.subTest(alias=alias, observed=observed):
                        read.return_value = observed
                        self.assertEqual(progress_history._supplier_address(alias), expected)  # pyright: ignore[reportPrivateUsage]
        marker = cast(dict[str, object], json.loads((session / "turn_wait.json").read_text()))
        self.assertEqual(marker["wait_kind"], "WaitingForSupplier")

    def test_claude_notice_preserves_postmaster_proof(self) -> None:
        name = "claude-postmaster"
        session, _, prompt = self.forwarded_supplier_wait(name, showrunner_wait=True)
        self.assert_forwarded_supplier_wait_stays_open(name, session, self.claude_notice(prompt.replace("merged", "held")))
        self.assert_supplier_finished(name, session, self.claude_notice(prompt))

    def test_resumed_director_receives_a_bare_codex_prompt(self) -> None:
        name = "resumed-supplier"
        session, _, _ = self.forwarded_supplier_wait(name, showrunner_wait=True)
        supplier = fixture_member("showrunner", name="reservation")
        director, = staff.active(staff.snapshot(), "unit")
        resumed = replace(director, current_session=staff.native_id(fixture_runtime_id("resumed-director")))
        prompt = f"Go.\nSender native id: session:{supplier.current_session}\nSent: 02:14 +07"
        with staff.supplied_snapshot(staff.StaffSnapshot((supplier, resumed))):
            progress_history.finish_turn_wait(session, supplier.current_session, source="PEER", prompt=prompt)
            self.assertTrue((session / "turn_wait.json").exists())
            self.assert_supplier_finished(name, session, prompt, resumed.current_session)

    def test_pending_forward_preserves_body_whitespace_and_ignores_the_record_counter(self) -> None:
        name = "pending-exact-body"
        session, _, prompt = self.forwarded_supplier_wait(name, "\nThe checkpoint is merged.\n\nTag: 1029000-1\n\n")
        self.assertFalse((self.root / "state/message/postmaster/forwards").exists())
        progress_history.finish_turn_wait(session, "director", source="PEER", prompt=prompt)
        progress_history.finish_turn_wait(session, "director", source="PEER", prompt=prompt)
        waits = [event for event in self.read_events(name) if str(event["event_type"]).startswith("wait_")]
        self.assertEqual([event["event_type"] for event in waits], ["wait_started", "wait_finished"])
        self.assertEqual((waits[1]["wait_id"], waits[1]["owner_session"], waits[1]["phase_instance_id"]),
                         (waits[0]["wait_id"], "director", waits[0]["phase_instance_id"]))
        self.assertEqual(cast(dict[str, object], waits[1]["wait_end"])["epoch"], 1030)
        self.assertFalse((session / "turn_wait.json").exists())

    def test_write_once_reply_ends_wait_with_a_forward_completion_record(self) -> None:
        name = "forward-complete"
        session, record, prompt = self.forwarded_supplier_wait(name)
        forwards = record.parent.parent / "forwards"
        forwards.mkdir()
        # Completion ids do not decide whether this director was a target.
        _ = (forwards / record.name).write_text(json.dumps({"forwarded": ["another-director"]}))
        progress_history.finish_turn_wait(session, "director", source="PEER", prompt=prompt)
        waits = [event for event in self.read_events(name) if str(event["event_type"]).startswith("wait_")]
        self.assertEqual([event["event_type"] for event in waits], ["wait_started", "wait_finished"])
        self.assertEqual(waits[1]["wait_id"], waits[0]["wait_id"])
        self.assertFalse((session / "turn_wait.json").exists())

    def test_old_form_reply_ends_wait_without_validating_extra_fields(self) -> None:
        old_fields: tuple[tuple[str, object], ...] = (
            ("pending", []), ("done", ["director"]), ("unknown", []), ("pending", "director"),
        )
        for index, (forward, forwarded) in enumerate(old_fields):
            with self.subTest(forward=forward, forwarded=forwarded):
                name = f"forward-old-form-{index}"
                session, record, prompt = self.forwarded_supplier_wait(name)
                fields = cast(dict[str, object], json.loads(record.read_text()))
                fields.update(forward=forward, forwarded=forwarded)
                _ = record.write_text(json.dumps(fields))
                progress_history.finish_turn_wait(session, "director", source="PEER", prompt=prompt)
                waits = [event for event in self.read_events(name) if str(event["event_type"]).startswith("wait_")]
                self.assertEqual([event["event_type"] for event in waits], ["wait_started", "wait_finished"])
                self.assertEqual(waits[1]["wait_id"], waits[0]["wait_id"])
                self.assertFalse((session / "turn_wait.json").exists())

    def test_missing_reply_record_leaves_the_supplier_wait_open(self) -> None:
        name = "forward-missing"
        session, record, prompt = self.forwarded_supplier_wait(name)
        record.unlink()
        self.assert_forwarded_supplier_wait_stays_open(name, session, prompt)

    def test_duplicate_reply_records_leave_the_supplier_wait_open(self) -> None:
        name = "forward-duplicate"
        session, record, prompt = self.forwarded_supplier_wait(name)
        _ = record.with_name("1030000-3.json").write_bytes(record.read_bytes())
        self.assert_forwarded_supplier_wait_stays_open(name, session, prompt)

    def test_reply_socket_and_target_must_match_the_supplier_wait(self) -> None:
        name = "forward-address-mismatch"
        session, record, prompt = self.forwarded_supplier_wait(name)
        valid = cast(dict[str, object], json.loads(record.read_text()))
        mismatches: tuple[tuple[str, object], ...] = (
            ("socket", "uds:/another-supplier.sock"), ("targets", ["another-director"]),
        )
        for field, value in mismatches:
            with self.subTest(field=field):
                _ = record.write_text(json.dumps({**valid, field: value}))
                self.assert_forwarded_supplier_wait_stays_open(name, session, prompt)

    def test_direct_supplier_reply_ends_wait_without_a_reply_record(self) -> None:
        name = "direct-supplier-reply"
        session, record, _ = self.forwarded_supplier_wait(name)
        record.unlink()
        prompt = '<cross-session-message from="uds:/supplier.sock">The checkpoint is merged.</cross-session-message>'
        progress_history.finish_turn_wait(session, "director", source="PEER", prompt=prompt)
        waits = [event for event in self.read_events(name) if str(event["event_type"]).startswith("wait_")]
        self.assertEqual([event["event_type"] for event in waits], ["wait_started", "wait_finished"])
        self.assertEqual(waits[1]["wait_id"], waits[0]["wait_id"])
        self.assertFalse((session / "turn_wait.json").exists())

        from scripts.message import sessions as messaging_sessions

        owner = fixture_member("producer", name="supplier")
        other = fixture_member("producer", name="other-supplier")
        records: list[messaging_sessions.SessionRecord] = [{
            "sessionId": owner.current_session, "name": "other-supplier", "formerNames": ["former-only"],
            "messagingSocketPath": "/correct.sock", "pid": 123, "updatedAt": 1, "tmux": "",
        }, {
            "sessionId": other.current_session, "name": "supplier", "formerNames": [],
            "messagingSocketPath": "/wrong.sock", "pid": 456, "updatedAt": 1, "tmux": "",
        }]
        resolver = session_staff.RowResolver(staff.snapshot())
        for alias, expected in (("supplier", progress_history.NamedSupplier("uds:/correct.sock")),
                                ("session:" + owner.current_session, progress_history.NamedSupplier("uds:/correct.sock")),
                                ("former-only", progress_history.NoNamedSupplier("supplier alias has 0 live addresses"))):
            with self.subTest(supplier_alias=alias), patch.object(messaging_sessions, "live_sessions", return_value=records):
                self.assertEqual(progress_history._supplier_address(alias, resolver=resolver), expected)  # pyright: ignore[reportPrivateUsage]

    def assert_unit_supplier_wait_finishes(self, name: str, open_phases: Literal[0, 2], *, forwarded: bool) -> Path:
        session, record, prompt = self.forwarded_supplier_wait(name, open_phases=open_phases, showrunner_wait=True)
        started, = [event for event in self.read_events(name) if str(event["event_type"]).startswith("wait_")]
        self.assertEqual(started["event_type"], "wait_started")
        self.assertEqual(started["wait_scope"], "unit")
        self.assertEqual(started["target_work"], "Waiting on linus for the checkpoint")
        self.assertEqual(started["wait_by"], "reservation")
        self.assertEqual(started["wait_reason"], "the answer arrives")
        self.assertEqual(started["wait_attribution"], {"state": "UnitTarget"})
        self.assertEqual(started["expected_supplier"], {"state": "NamedSupplier", "address": "showrunner:reservation"})
        self.assertEqual(started.get("phase_instance_id", ""), "")
        other = '<cross-session-message from="uds:/other.sock" from-name="linus">Ready.</cross-session-message>'
        self.assert_forwarded_supplier_wait_stays_open(name, session, other)
        if not forwarded:
            record.unlink()
            prompt = '<cross-session-message from="uds:/supplier.sock">The checkpoint is merged.</cross-session-message>'
        progress_history.finish_turn_wait(session, "director", source="PEER", prompt=prompt)
        waits = [event for event in self.read_events(name) if str(event["event_type"]).startswith("wait_")]
        self.assertEqual([event["event_type"] for event in waits], ["wait_started", "wait_finished"])
        finished = waits[1]
        self.assertEqual(finished["wait_id"], started["wait_id"])
        self.assertEqual(finished["wait_end"], {"state": "Finished", "at": finished["timestamp"], "epoch": 1030})
        self.assertFalse((session / "turn_wait.json").exists())
        return session

    def test_forwarded_showrunner_reply_closes_a_unit_wait_without_an_open_phase(self) -> None:
        _ = self.assert_unit_supplier_wait_finishes("no-phase-supplier", 0, forwarded=True)

    def test_direct_showrunner_reply_closes_a_unit_wait_without_pausing_either_open_phase(self) -> None:
        name = "parallel-phase-supplier"
        session = self.assert_unit_supplier_wait_finishes(name, 2, forwarded=False)
        for phase in ("6", "7"):
            _ = self.run_command("finish-phase", "--session-dir", str(session), "--phase-id", phase,
                                 "--status", "completed", at=1090)
        finished = [event for event in self.read_events(name) if event["event_type"] == "phase_finished"]
        self.assertEqual([(event["phase_elapsed_seconds"], event["phase_active_seconds"]) for event in finished],
                         [(80, 80), (75, 75)])

    def test_different_work_replaces_a_unit_wait_on_the_same_supplier(self) -> None:
        name = "unit-wait-target-change"
        session = self.start_run(name, 1000)
        first = "Waiting on uds:/supplier.sock for the first checkpoint"
        second = "Waiting on uds:/supplier.sock for the second checkpoint"
        with patch.dict(os.environ, {"UNIT_NOW_EPOCH": "1020", "CLAUDE_PROBE_SESSION": "0"}):
            self.assertTrue(progress_history.record_turn_wait(session, "director", f"blocked: {first}"))
            os.environ["UNIT_NOW_EPOCH"] = "1030"
            self.assertTrue(progress_history.record_turn_wait(session, "director", f"BLOCKED: {first}"))
            self.assertTrue(progress_history.record_turn_wait(session, "director", f"blocked: {second}"))
            marker = cast(dict[str, object], json.loads((session / "turn_wait.json").read_text()))
            os.environ["UNIT_NOW_EPOCH"] = "1040"
            prompt = '<cross-session-message from="uds:/supplier.sock">The checkpoint is merged.</cross-session-message>'
            progress_history.finish_turn_wait(session, "director", source="PEER", prompt=prompt)
        waits = [event for event in self.read_events(name) if str(event["event_type"]).startswith("wait_")]
        self.assertEqual([(event["event_type"], event["target_work"]) for event in waits],
                         [("wait_started", first), ("wait_unclosed", first),
                          ("wait_started", second), ("wait_finished", second)])
        original, closed, replacement, finished = waits
        self.assertEqual(closed["wait_id"], original["wait_id"])
        self.assertNotEqual(replacement["wait_id"], original["wait_id"])
        self.assertEqual((marker["target_work"], marker["wait_id"]), (second, replacement["wait_id"]))
        self.assertEqual((replacement["wait_by"], finished["wait_id"]), ("a peer", replacement["wait_id"]))
        self.assertEqual(replacement["wait_reason"], "the answer arrives")
        self.assertFalse((session / "turn_wait.json").exists())

    def test_unit_wait_uses_the_staff_name_for_a_supplier_address(self) -> None:
        supplier = fixture_member("producer", name="build-director")
        socket = "/fixture/build-director.sock"
        records = [{"sessionId": supplier.current_session, "messagingSocketPath": socket}]
        for address in (f"session:{supplier.current_session}", f"uds:{socket}"):
            with self.subTest(address=address):
                name = f"unit-wait-staff-{address.partition(':')[0]}"
                session = self.start_run(name, 1000)
                with (patch.dict(os.environ, {"UNIT_NOW_EPOCH": "1020", "CLAUDE_PROBE_SESSION": "0"}),
                      patch("scripts.message.sessions.live_sessions", return_value=records)):
                    declaration = f"blocked: waiting on {address} for the build"
                    self.assertTrue(progress_history.record_turn_wait(session, "director", declaration))
                started, = [event for event in self.read_events(name) if event["event_type"] == "wait_started"]
                self.assertEqual(started["wait_by"], "build-director")
                self.assertEqual(started["expected_supplier"], {"state": "NamedSupplier", "address": address})

    def test_typed_answer_closes_a_unit_wait_after_declaration_recovery(self) -> None:
        name = "unit-user-wait-recovery"
        session = self.start_run(name, 1000)
        message = "decision: choose the next phase"
        with patch.dict(os.environ, {"UNIT_NOW_EPOCH": "1020", "CLAUDE_PROBE_SESSION": "0"}):
            with stop_once(progress_history, "_record_wait"), self.assertRaises(InjectedStop):
                _ = progress_history.record_turn_wait(session, "director", message)
            self.assertTrue(progress_history.record_turn_wait(session, "director", message))
            os.environ["UNIT_NOW_EPOCH"] = "1030"
            progress_history.finish_turn_wait(session, "director", source="TYPED", prompt="Continue.")
        started, finished = [event for event in self.read_events(name) if str(event["event_type"]).startswith("wait_")]
        self.assertEqual((started["event_type"], started["wait_scope"], started["wait_by"]),
                         ("wait_started", "unit", "the user"))
        self.assertEqual(started["target_work"], "Choose the next phase")
        self.assertEqual(started["wait_reason"], "the answer arrives")
        self.assertEqual(finished["wait_id"], started["wait_id"])
        self.assertEqual(finished["wait_end"], {"state": "Finished", "at": finished["timestamp"], "epoch": 1030})
        self.assertFalse((session / "turn_wait.json").exists())

    def test_malformed_reply_record_is_rejected_after_one_read_without_sleep(self) -> None:
        session, record, prompt = self.forwarded_supplier_wait("forward-read-malformed")
        for malformed in ('{"at_ms":', "[]", OSError("record is unreadable")):
            with self.subTest(malformed=malformed), patch.object(
                Path, "read_text", side_effect=[malformed]
            ) as read_record, patch("time.sleep") as pause:
                message = _supplier_message("uds:/supplier.sock", prompt, "director")
                if not isinstance(message, progress_history.UnverifiedSupplierMessage):
                    self.fail("malformed record verified a reply")
                self.assertEqual(message.rejection, progress_history.SupplierMessageRejection.NO_RECORD)
                self.assertEqual(read_record.call_count, 1)
                pause.assert_not_called()
        _ = record.write_text('{"at_ms":')
        self.assert_forwarded_supplier_wait_stays_open("forward-read-malformed", session, prompt)

    def test_complete_reply_object_with_invalid_fields_is_not_retried(self) -> None:
        session, record, prompt = self.forwarded_supplier_wait("forward-invalid-no-retry")
        complete = record.read_text()
        with patch.object(Path, "read_text", side_effect=["{}", complete]) as read_record, patch(
            "time.sleep"
        ) as pause:
            message = _supplier_message("uds:/supplier.sock", prompt, "director")
            if not isinstance(message, progress_history.UnverifiedSupplierMessage):
                self.fail("invalid record fields verified a reply")
            self.assertEqual(message.rejection, progress_history.SupplierMessageRejection.NO_RECORD)
            read_record.assert_called_once_with(encoding="utf-8")
            pause.assert_not_called()
        self.assertTrue((session / "turn_wait.json").exists())

    def test_record_timestamp_must_match_the_forward_even_when_the_filename_matches(self) -> None:
        name = "forward-time-mismatch"
        session, record, prompt = self.forwarded_supplier_wait(name)
        fields = cast(dict[str, object], json.loads(record.read_text()))
        fields["at_ms"] = 1029999
        _ = record.write_text(json.dumps(fields))
        self.assert_forwarded_supplier_wait_stays_open(name, session, prompt)

    def test_body_whitespace_difference_leaves_the_supplier_wait_open(self) -> None:
        name = "forward-body-mismatch"
        session, record, prompt = self.forwarded_supplier_wait(name, "The checkpoint is merged.\n")
        fields = cast(dict[str, object], json.loads(record.read_text()))
        fields["body"] = "The checkpoint is merged."
        _ = record.write_text(json.dumps(fields))
        self.assert_forwarded_supplier_wait_stays_open(name, session, prompt)

    def test_invalid_reply_record_schema_leaves_the_supplier_wait_open(self) -> None:
        name = "forward-invalid-schema"
        session, record, prompt = self.forwarded_supplier_wait(name)
        valid = cast(dict[str, object], json.loads(record.read_text()))
        invalid_fields: tuple[tuple[str, object], ...] = (
            ("targets", "director"), ("at_ms", True), ("senders", []),
        )
        for field, invalid in invalid_fields:
            with self.subTest(field=field):
                _ = record.write_text(json.dumps({**valid, field: invalid}))
                self.assert_forwarded_supplier_wait_stays_open(name, session, prompt)
        _ = record.write_text("{unfinished record")
        self.assert_forwarded_supplier_wait_stays_open(name, session, prompt)

    def test_verified_forward_cannot_finish_another_owners_wait(self) -> None:
        name = "forward-wrong-owner"
        session, record, prompt = self.forwarded_supplier_wait(name)
        fields = cast(dict[str, object], json.loads(record.read_text()))
        fields["targets"] = ["director", "different-owner"]
        _ = record.write_text(json.dumps(fields))
        before = self.read_events(name)
        marker = (session / "turn_wait.json").read_bytes()
        progress_history.finish_turn_wait(session, "different-owner", source="PEER", prompt=prompt)
        self.assertEqual(self.read_events(name), before)
        self.assertEqual((session / "turn_wait.json").read_bytes(), marker)

    def test_repeated_supplier_declaration_reuses_the_open_wait_after_an_unrelated_prompt(self) -> None:
        session = self.covered_wait_phase("declared-repeat")
        with patch.dict(os.environ, {"UNIT_NOW_EPOCH": "1020", "CLAUDE_PROBE_SESSION": "0"}):
            self.assertTrue(progress_history.record_turn_wait(session, "director", "blocked: waiting on uds:/supplier.sock"))
            marker = (session / "turn_wait.json").read_text()
            os.environ["UNIT_NOW_EPOCH"] = "1030"
            progress_history.finish_turn_wait(session, "director", source="PEER",
                                             prompt='<cross-session-message from="uds:/other.sock">Ready.</cross-session-message>')
            os.environ["UNIT_NOW_EPOCH"] = "1040"
            self.assertTrue(progress_history.record_turn_wait(session, "director", "blocked: waiting on uds:/supplier.sock for review"))
        waits = [event for event in self.read_events("declared-repeat") if str(event["event_type"]).startswith("wait_")]
        self.assertEqual(len(waits), 1)
        self.assertEqual((waits[0]["event_type"], waits[0]["wait_started_epoch"], waits[0]["owner_session"]),
                         ("wait_started", 1020, "director"))
        self.assertEqual((session / "turn_wait.json").read_text(), marker)

    def test_turn_wait_rerun_after_event_before_marker_keeps_one_wait(self) -> None:
        name = "stopped-wait-publication"
        session = self.covered_wait_phase(name)
        message = "blocked: waiting on uds:/supplier.sock"
        with patch.dict(os.environ, {"UNIT_NOW_EPOCH": "1020", "CLAUDE_PROBE_SESSION": "0"}):
            with stop_once(progress_history, "_record_wait"), self.assertRaises(InjectedStop):
                _ = progress_history.record_turn_wait(session, "director", message)
            self.assertTrue(progress_history.record_turn_wait(session, "director", message))
        waits = [event for event in self.read_events(name) if event["event_type"] == "wait_started"]
        self.assertEqual(len(waits), 1)
        marker = cast(dict[str, object], json.loads((session / "turn_wait.json").read_text()))
        self.assertEqual(marker["wait_id"], waits[0]["wait_id"])

    def test_typed_answer_finishes_a_wait_after_event_before_marker_publication(self) -> None:
        name = "typed-answer-after-wait-stop"
        session = self.covered_wait_phase(name)
        marker_path = session / "turn_wait.json"
        with patch.dict(os.environ, {"UNIT_NOW_EPOCH": "1020", "CLAUDE_PROBE_SESSION": "0"}):
            with stop_once(progress_history, "_record_wait"), self.assertRaises(InjectedStop):
                _ = progress_history.record_turn_wait(session, "director", "decision: choose the next phase")
            marker = cast(dict[str, object], json.loads(marker_path.read_text()))
            self.assertNotIn("wait_id", marker)
            starts = [event for event in self.read_events(name) if event["event_type"] == "wait_started"]
            self.assertEqual(len(starts), 1)
            self.assertEqual(marker["declaration_id"], starts[0]["declaration_id"])
            os.environ["UNIT_NOW_EPOCH"] = "1030"
            progress_history.finish_turn_wait(session, "director", source="TYPED", prompt="Continue.")
            progress_history.finish_turn_wait(session, "director", source="TYPED", prompt="Continue.")
        waits = [event for event in self.read_events(name) if str(event["event_type"]).startswith("wait_")]
        self.assertEqual([event["event_type"] for event in waits], ["wait_started", "wait_finished"])
        self.assertEqual(waits[1]["wait_id"], starts[0]["wait_id"])
        self.assertEqual(waits[1]["wait_end"], {"state": "Finished", "at": waits[1]["timestamp"], "epoch": 1030})
        self.assertFalse(marker_path.exists())

    def test_start_phase_rerun_after_state_before_event_repairs_the_history(self) -> None:
        name = "stopped-phase-publication"
        session = self.start_run(name, 1000)
        arguments = ["start-phase", "--session-dir", str(session), "--phase-id", "13", "--phase-title", "Rerun"]
        with stop_once(progress_history, "_append_event", when="before",
                       argument=1, matches=lambda value: isinstance(value, dict)
                       and cast(dict[str, object], value).get("event_type") == "phase_started"):
            with self.assertRaises(InjectedStop):
                _ = self.run_command(*arguments, at=1020)
        _ = self.run_command(*arguments, at=1020)
        events = [event for event in self.read_events(name) if event["event_type"] == "phase_started"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["phase_id"], "13")

    def test_start_phase_retry_repairs_history_when_the_plan_is_unreadable(self) -> None:
        for kind, error_text in (("decode", "invalid start byte"), ("missing", "No such file or directory")):
            with self.subTest(error=kind):
                name = f"stopped-phase-{kind}"
                session = self.start_run(name, 1000)
                plan = self.working_dir / "docs" / f"{name}.md"
                arguments = ("start-phase", "--session-dir", str(session), "--phase-id", "13", "--phase-title", "Rerun")
                with stop_once(progress_history, "_append_event", when="before", argument=1,
                               matches=lambda value: isinstance(value, dict)
                               and cast(dict[str, object], value).get("event_type") == "phase_started"):
                    with self.assertRaises(InjectedStop):
                        _ = self.run_command(*arguments, at=1020)
                if kind == "decode":
                    _ = plan.write_bytes(b"\xff")
                else:
                    plan.unlink()
                _ = self.run_command(*arguments, at=1030)
                warnings = self.last_recorder_stderr.splitlines()
                self.assertEqual(len(warnings), 1)
                self.assertIn(str(plan), warnings[0])
                self.assertIn(error_text, warnings[0])
                events = [event for event in self.read_events(name) if event["event_type"] == "phase_started"]
                self.assertEqual([event["phase_id"] for event in events], ["13"])

    def test_turn_wait_rerun_with_stale_marker_recovers_the_replacement(self) -> None:
        name = "replacement-wait-stop"
        session = self.covered_wait_phase(name)
        message = "decision: choose the next phase"
        marker_path = session / "turn_wait.json"
        with patch.dict(os.environ, {"UNIT_NOW_EPOCH": "1020", "CLAUDE_PROBE_SESSION": "0"}):
            self.assertTrue(progress_history.record_turn_wait(session, "director", message))
            original = cast(dict[str, object], json.loads(marker_path.read_text()))
            progress_history.finish_turn_wait(session, "director", source="TYPED", prompt="Continue.")
            _ = marker_path.write_text(json.dumps(original))
            with stop_once(progress_history, "_record_wait"), self.assertRaises(InjectedStop):
                _ = progress_history.record_turn_wait(session, "director", message)
            starts = [event for event in self.read_events(name) if event["event_type"] == "wait_started"]
            self.assertEqual(len(starts), 2)
            replacement_id = starts[-1]["wait_id"]
            stale = cast(dict[str, object], json.loads(marker_path.read_text()))
            stale["wait_id"] = original["wait_id"]
            _ = marker_path.write_text(json.dumps(stale))
            self.assertTrue(progress_history.record_turn_wait(session, "director", message))
        starts = [event for event in self.read_events(name) if event["event_type"] == "wait_started"]
        self.assertEqual([event["wait_id"] for event in starts], [original["wait_id"], replacement_id])
        self.assertEqual(cast(dict[str, object], json.loads(marker_path.read_text()))["wait_id"], replacement_id)

    def test_ambiguous_turn_wait_does_not_adopt_an_orphan(self) -> None:
        name = "cross-phase-wait-stop"
        session = self.covered_wait_phase(name)
        message = "blocked: waiting on uds:/supplier.sock"
        with patch.dict(os.environ, {"UNIT_NOW_EPOCH": "1020", "CLAUDE_PROBE_SESSION": "0"}):
            with stop_once(progress_history, "_record_wait"), self.assertRaises(InjectedStop):
                _ = progress_history.record_turn_wait(session, "director", message)
            _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "7",
                                 "--phase-title", "Another phase", at=1030)
            self.assertTrue(progress_history.record_turn_wait(session, "director", message))
        events = self.read_events(name)
        original, closed, replacement = [event for event in events if str(event["event_type"]).startswith("wait_")]
        self.assertEqual((original["event_type"], original["phase_id"]), ("wait_started", "6"))
        self.assertEqual((closed["event_type"], closed["wait_id"]), ("wait_unclosed", original["wait_id"]))
        self.assertEqual((replacement["event_type"], replacement["wait_scope"]), ("wait_started", "unit"))
        marker = cast(dict[str, object], json.loads((session / "turn_wait.json").read_text()))
        self.assertEqual(marker["wait_id"], replacement["wait_id"])
        self.assertNotEqual(marker["wait_id"], original["wait_id"])

    def test_phase_finish_closes_an_open_declared_supplier_wait_as_unclosed(self) -> None:
        session = self.covered_wait_phase("declared-phase-end")
        with patch.dict(os.environ, {"UNIT_NOW_EPOCH": "1020", "CLAUDE_PROBE_SESSION": "0"}):
            self.assertTrue(progress_history.record_turn_wait(session, "director", "blocked: waiting on uds:/supplier.sock"))
        _ = self.run_command("finish-phase", "--session-dir", str(session), "--status", "completed", at=1050)
        events = self.read_events("declared-phase-end")
        started, closed = [event for event in events if str(event["event_type"]).startswith("wait_")]
        self.assertEqual((closed["event_type"], closed["wait_end"]), ("wait_unclosed", {"state": "Unclosed"}))
        self.assertEqual((closed["wait_id"], closed["wait_started_epoch"], closed["phase_instance_id"]),
                         (started["wait_id"], 1020, started["phase_instance_id"]))
        self.assertLess(events.index(closed), next(index for index, event in enumerate(events)
                                                 if event["event_type"] == "phase_finished"))

    def test_thread_wait_retains_its_own_pass_with_shared_server_and_fix_worker_names(self) -> None:
        for same_phase, suffix, with_roster in product((False, True), ("test", "fix"), (True, False)):
            staff_file = self.root / f"staff-{same_phase}-{suffix}-{with_roster}.json"
            with self.subTest(same_phase=same_phase, suffix=suffix, with_roster=with_roster), isolated_staff_file(staff_file, {}):
                _ = staff_file.write_text(json.dumps({"schema": 2, "rows": []}))
                name = f"thread-waits-{same_phase}-{suffix}-{with_roster}"
                session = self.start_run(name, 1000, staff_owned=True)
                _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "6",
                                     "--phase-title", "Wait coverage", at=1010)
                owner = staff.by_current_session(fixture_runtime_id(f"main-{name}"))
                assert owner is not None
                workers = {name: fixture_worker(name, owner.id, runtime_id=fixture_runtime_id(thread))
                           for name, thread in (("unit-impl", "impl-thread"), (f"unit-{suffix}", "test-thread"))}
                if with_roster:
                    atomic_file.write_text_atomic(session / "mesh_roster.json", json.dumps({
                        name: {"staff_id": row.id} for name, row in workers.items()}))
                for slot, phase, worker in (("impl", "6", "unit-impl"),
                                            ("test", "6" if same_phase else "7", f"unit-{suffix}")):
                    if phase == "7":
                        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "7",
                                             "--phase-title", "Parallel phase", at=1020)
                    self.team_slot = slot
                    _ = self.run_command("start-pass", "--session-dir", str(session), "--phase-id", phase,
                                         "--pass-kind", "impl", "--activity", "work", "--called-task", "direct.impl",
                                         "--worker-name", worker, "--worker-id", workers[worker].id,
                                         "--called-family", "codex", "--called-model", "gpt-called", at=1021)
                self.team_slot = "impl"
                ids: list[str] = []
                for thread in (fixture_runtime_id("impl-thread"), fixture_runtime_id("test-thread")):
                    ids.append(self.run_command("start-wait", "--session-dir", str(session),
                        "--worker-thread-id", thread, "--owner-session", thread,
                        "--kind", "WaitingForMemoryOrSlot", at=1030))
                _ = self.run_command("finish-wait", "--session-dir", str(session), "--wait-id", ids[0], at=1040)
                _ = self.run_command("finish-phase", "--session-dir", str(session), "--phase-id",
                                     "6" if same_phase else "7", "--status", "completed", at=1050)
                events = self.read_events(name)
                passes = {str(event["worker_name"]): event for event in events if event["event_type"] == "pass_started"}
                report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1060)))
                waits = {str(wait["owner_session"]): wait for wait in cast(list[dict[str, object]], report["waits"])}
                for thread, worker in ((fixture_runtime_id("impl-thread"), "unit-impl"), (fixture_runtime_id("test-thread"), f"unit-{suffix}")):
                    wait = waits[thread]
                    started = next(event for event in events if event["event_type"] == "wait_started"
                                   and event["owner_session"] == thread)
                    self.assertEqual((wait["worker_name"], wait["pass_instance_id"], wait["phase_instance_id"]),
                                     (worker, passes[worker]["pass_instance_id"], passes[worker]["phase_instance_id"]))
                    self.assertEqual((started["worker_name"], started["pass_instance_id"], started["phase_instance_id"]),
                                     (wait["worker_name"], wait["pass_instance_id"], wait["phase_instance_id"]))
                completed = cast(dict[str, object], waits[fixture_runtime_id("impl-thread")]["wait_end"])
                self.assertEqual((completed["state"], completed["epoch"]), ("Finished", 1040))
                self.assertEqual(waits[fixture_runtime_id("test-thread")]["wait_end"], {"state": "Unclosed"})

    def test_thread_attribution_miss_never_reports_candidate_phases_as_covered_zero(self) -> None:
        session = self.start_run("thread-miss", 1000, staff_owned=True)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "6",
                             "--phase-title", "Wait coverage", at=1010)
        owner = staff.by_current_session(fixture_runtime_id("main-thread-miss"))
        assert owner is not None
        member = fixture_worker("unit-impl", owner.id, runtime_id=fixture_runtime_id("impl-thread"))
        self.team_slot = "impl"
        _ = self.run_command("start-pass", "--session-dir", str(session), "--phase-id", "6",
                             "--pass-kind", "impl", "--activity", "work", "--called-task", "direct.impl",
                             "--worker-name", member.name, "--worker-id", member.id,
                             "--called-family", "codex", "--called-model", "gpt-called", at=1015)
        original = json.dumps(self.read_state(session))
        for failure in ("session", "passes", "phase"):
            state = cast(dict[str, object], json.loads(original))
            thread = member.current_session
            if failure == "session":
                thread = fixture_runtime_id("unregistered-thread")
            elif failure == "passes":
                passes = cast(dict[str, object], state["pass"])
                passes["peer"] = dict(cast(dict[str, object], passes["impl"]))
            else:
                state["open_phases"] = []
            atomic_file.write_text_atomic(session / unit_runs.STATE_FILE, json.dumps(state))
            printed_id = self.run_command("start-wait", "--session-dir", str(session), "--worker-thread-id", thread,
                                          "--owner-session", thread, "--kind", "WaitingForQuotaRefusal", at=1020)
            self.assertEqual(printed_id, "")
        atomic_file.write_text_atomic(session / unit_runs.STATE_FILE, original)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1030)))
        phase = cast(list[dict[str, object]], report["phases"])[0]
        self.assertEqual((phase["state"], report["missing_record_n"], report["attribution_miss_n"]), ("UncertainCoverage", 3, 3))
        self.assertNotIn("wait_n", phase)
        self.assertEqual(len(cast(list[object], phase["attribution_miss_ids"])), 3)
        for miss in cast(list[dict[str, object]], report["missing"]):
            attribution = cast(dict[str, object], miss["wait_attribution"])
            self.assertTrue(attribution["reason"])
            self.assertTrue(attribution["candidates"])

    def test_uncertain_coverage_counts_repeated_reasons_in_first_seen_order(self) -> None:
        session = self.covered_wait_phase("repeated-uncertainty")
        owner = fixture_member("showrunner", name="wait-owner")
        state = self.read_state(session)
        state["owner_staff_id"] = owner.id
        atomic_file.write_text_atomic(session / unit_runs.STATE_FILE, json.dumps(state))
        for name, thread in (("unit-impl", "impl-thread"), ("unit-test", "test-thread")):
            _ = fixture_worker(name, owner.id, runtime_id=fixture_runtime_id(thread))
        printed_ids = [self.run_command(
            "start-wait", "--session-dir", str(session), "--worker-thread-id", fixture_runtime_id(thread),
            "--owner-session", fixture_runtime_id(thread), "--kind", "WaitingForMemoryOrSlot", at=1020 + index,
        ) for index, thread in enumerate(("impl-thread", "test-thread", *("impl-thread",) * 4))]
        self.assertEqual(printed_ids, [""] * 6)
        wait_ids = [event["wait_id"] for event in self.read_events("repeated-uncertainty")
                    if event["event_type"] == "wait_not_recorded"]
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1030)))
        phase, = cast(list[dict[str, object]], report["phases"])
        self.assertEqual(phase["state"], "UncertainCoverage")
        self.assertEqual(phase["reason"], "worker unit-impl has 0 active pass matches (5 times); "
                         + "worker unit-test has 0 active pass matches")
        self.assertEqual(phase["attribution_miss_ids"], wait_ids)
        missing = cast(list[dict[str, object]], report["missing"])
        expected_candidates = [candidate for wait in missing
                               for candidate in cast(list[object], cast(dict[str, object], wait["wait_attribution"])["candidates"])]
        self.assertEqual(len(expected_candidates), 6)
        self.assertEqual(phase["candidates"], expected_candidates)

    def test_checkpoint_identity_survives_reopening_runs_and_active_later_instances(self) -> None:
        for across_runs in (False, True):
            for active_later in (False, True):
                for associations in (0, 1, 2):
                    with self.subTest(across_runs=across_runs, active_later=active_later, associations=associations):
                        name = f"checkpoint-{across_runs}-{active_later}-{associations}"
                        first = self.covered_wait_phase(name)
                        commit = self.fixture_commit(name)
                        if associations:
                            _ = self.run_command("checkpoint", "--session-dir", str(first), "--phase", "6", "--commit", commit, at=1015)
                        _ = self.run_command("finish-phase", "--session-dir", str(first), "--status", "completed", at=1020)
                        second = self.start_run(name + "-other", 1021) if across_runs else first
                        _ = self.run_command("start-phase", "--session-dir", str(second), "--phase-id", "6",
                                             "--phase-title", "Reopened", at=1030)
                        if associations == 2:
                            _ = self.run_command("checkpoint", "--session-dir", str(second), "--phase", "6", "--commit", commit, at=1035)
                        if not active_later:
                            _ = self.run_command("finish-phase", "--session-dir", str(second), "--status", "completed", at=1040)
                        wait_id = self.run_command("start-checkpoint-wait", "--commit", commit,
                            "--working-dir", str(self.working_dir), "--phase-id", "6", "--owner-session", "receiver", at=1050)
                        _ = self.run_command("finish-external-wait", "--wait-id", wait_id, at=1060)
                        report = cast(dict[str, object], json.loads(self.run_command("waits", at=1070)))
                        # Each subcase has its own history selection. Remove earlier
                        # fixture runs so one commit cannot acquire other owners.
                        phases = cast(list[dict[str, object]], report["phases"])
                        if associations == 1:
                            waits = cast(list[dict[str, object]], report["waits"])
                            self.assertEqual(sorted((str(phase["state"]), int(str(phase["wait_n"]))) for phase in phases), [("Covered", 0), ("Covered", 1)])
                            first_start = next(event for event in self.read_events(name) if event["event_type"] == "phase_started")
                            self.assertEqual(waits[0]["phase_instance_id"], first_start["phase_instance_id"])
                            self.assertEqual(cast(dict[str, object], waits[0]["wait_end"])["state"], "Finished")
                        else:
                            self.assertEqual([phase["state"] for phase in phases], ["UncertainCoverage", "UncertainCoverage"])
                            self.assertEqual(report["missing_record_n"], 1)
                            self.assertEqual(report["waits"], [])
                            for phase in phases:
                                self.assertTrue(phase["reason"])
                                self.assertEqual(len(cast(list[object], phase["candidates"])), 2)
                                self.assertNotIn("wait_n", phase)
                        for path in (self.history_dir / "runs").glob("*.jsonl"):
                            path.unlink()
                        (self.history_dir / "wait_attribution.jsonl").unlink()

    def test_finish_external_wait_reads_once_when_the_file_is_unchanged(self) -> None:
        wait_id = self.run_command("start-handoff-wait", "--production", "child", "--commit", "b" * 40,
                                   "--owner-session", "parent", "--reason", "child tests", at=1020)
        path = self.history_dir / "wait_attribution.jsonl"
        read = progress_history._external_wait_events  # pyright: ignore[reportPrivateUsage]

        with patch.object(progress_history, "_external_wait_events", wraps=read) as reader:
            _ = self.run_command("finish-external-wait", "--wait-id", wait_id, at=1040)
            reader.assert_called_once_with()
        _ = self.run_command("finish-external-wait", "--wait-id", wait_id, at=1050)
        _, finished = path.read_text().splitlines()
        self.assertEqual(json.loads(finished)["wait_end"]["epoch"], 1040)

    def test_finish_external_wait_reads_again_if_another_writer_finishes_first(self) -> None:
        wait_id = self.run_command("start-handoff-wait", "--production", "child", "--commit", "b" * 40,
                                   "--owner-session", "parent", "--reason", "child tests", at=1020)
        path = self.history_dir / "wait_attribution.jsonl"
        read = progress_history._external_wait_events  # pyright: ignore[reportPrivateUsage]

        def concurrent_read() -> list[dict[str, object]]:
            events = read()
            if len(events) == 1:
                with path.open("a") as output:
                    _ = output.write(json.dumps(dict(events[0], event_type="wait_finished")) + "\n")
            else:
                with path.with_suffix(".lock").open() as probe, self.assertRaises(BlockingIOError):
                    fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return events

        with patch.object(progress_history, "_external_wait_events", side_effect=concurrent_read) as reader:
            _ = self.run_command("finish-external-wait", "--wait-id", wait_id, at=1040)
            self.assertEqual(reader.call_count, 2)
        self.assertEqual(len(path.read_text().splitlines()), 2)

    def test_production_handoff_has_no_phase_attribution_or_phase_uncertainty(self) -> None:
        session = self.covered_wait_phase("handoff")
        wait_id = self.run_command("start-handoff-wait", "--production", "child-style", "--commit", "b" * 40,
                                   "--owner-session", "parent", "--reason", "child checkpoint tests", at=1020)
        report = cast(dict[str, object], json.loads(self.run_command("waits", at=1030)))
        handoff = cast(list[dict[str, object]], report["handoffs"])[0]
        self.assertEqual(handoff["wait_end"], {"state": "Open"})
        self.assertNotIn("phase_instance_id", handoff)
        self.assertEqual(cast(dict[str, object], handoff["wait_attribution"])["state"], "ProductionHandoff")
        self.assertTrue(cast(dict[str, object], handoff["wait_attribution"])["reason"])
        _ = self.run_command("finish-external-wait", "--wait-id", wait_id, at=1040)
        _ = self.run_command("finish-external-wait", "--wait-id", wait_id, at=1050)
        report = cast(dict[str, object], json.loads(self.run_command("waits", at=1060)))
        self.assertEqual(report["production_handoff_n"], 1)
        self.assertEqual(report["uncertain_phase_n"], 0)
        self.assertEqual(cast(dict[str, object], cast(list[dict[str, object]], report["handoffs"])[0]["wait_end"])["epoch"], 1040)
        phase_report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1060)))
        self.assertEqual(cast(list[dict[str, object]], phase_report["phases"])[0]["wait_n"], 0)
        self.assertEqual(phase_report["handoffs"], [])

    def test_checkpoint_from_another_worktree_marks_the_requested_phases_uncertain(self) -> None:
        first = self.start_run("other-checkpoint-owner", 1000)
        _ = self.run_command("start-phase", "--session-dir", str(first), "--phase-id", "7", "--phase-title", "Owner", at=1010)
        commit = self.fixture_commit("other checkpoint owner")
        _ = self.run_command("checkpoint", "--session-dir", str(first), "--phase", "7", "--commit", commit, at=1015)
        self.working_dir = self.root / "different-worktree"
        self.working_dir.mkdir()
        second = self.start_run("requested-worktree", 1020)
        _ = self.run_command("start-phase", "--session-dir", str(second), "--phase-id", "7", "--phase-title", "Requested", at=1030)
        _ = self.run_command("start-checkpoint-wait", "--commit", commit, "--working-dir", str(self.working_dir),
                             "--phase-id", "7", "--owner-session", "receiver", at=1040)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(second), at=1050)))
        phase, = cast(list[dict[str, object]], report["phases"])
        self.assertEqual((phase["state"], report["attribution_miss_n"]), ("UncertainCoverage", 1))
        self.assertNotIn("wait_n", phase)
        candidates = cast(list[dict[str, object]], phase["candidates"])
        self.assertEqual({candidate["run_id"] for candidate in candidates}, {first.name, second.name})
        self.assertEqual(len(candidates), 2)
        self.assertEqual(report["waits"], [])

    def test_director_wait_has_its_owner_and_requires_one_active_phase(self) -> None:
        session = self.covered_wait_phase("director-wait")
        _ = self.run_command("start-wait", "--session-dir", str(session), "--director", "--owner-session", "claude-director",
                             "--kind", "WaitingForMemoryOrSlot", at=1020)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "7", "--phase-title", "Concurrent", at=1030)
        _ = self.run_command("start-wait", "--session-dir", str(session), "--director", "--owner-session", "claude-director",
                             "--kind", "WaitingForMemoryOrSlot", at=1040)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1050)))
        wait, = cast(list[dict[str, object]], report["waits"])
        self.assertEqual((wait["owner_session"], wait["phase_id"]), ("claude-director", "6"))
        self.assertEqual(report["attribution_miss_n"], 1)
        miss, = cast(list[dict[str, object]], report["missing"])
        candidates = cast(list[dict[str, object]], cast(dict[str, object], miss["wait_attribution"])["candidates"])
        self.assertEqual({candidate["phase_id"] for candidate in candidates}, {"6", "7"})
        phases = cast(list[dict[str, object]], report["phases"])
        self.assertEqual([phase["state"] for phase in phases], ["UncertainCoverage", "UncertainCoverage"])
        self.assertTrue(all("wait_n" not in phase for phase in phases))

    def test_verify_wait_uses_the_named_phase_when_two_are_open(self) -> None:
        for family in ("claude", "codex"):
            with self.subTest(family=family):
                title = f"verify-named-wait-{family}"
                session = self.start_run(title, 1000, staff_owned=True)
                director = fixture_runtime_id(f"main-{title}")
                self.start_numbered_phase(session, "6", 1010)
                self.start_numbered_phase(session, "7", 1020)

                started = self.record_verify_named_wait(session, family, director)
                self.assertEqual((started["phase_id"], started["owner_session"]), ("7", director))

    def test_verify_wait_uses_the_pass_of_a_worker_named_director(self) -> None:
        name = "verify-worker-named-director"
        session = self.start_run(name, 1000, staff_owned=True)
        owner = staff.by_current_session(fixture_runtime_id(f"main-{name}"))
        assert owner is not None
        thread = fixture_runtime_id("worker-named-director")
        worker = fixture_worker("director", owner.id, runtime_id=thread)
        self.start_numbered_phase(session, "6", 1010)
        self.start_numbered_phase(session, "7", 1015)
        self.start_slot_pass(session, worker.name, "impl", 1020, "gpt-called", 0,
                             "--phase-id", "6", "--worker-id", worker.id, worker_name=worker.name)
        opened, = self.phase_events(session.name, "pass_started")

        wait = self.record_verify_named_wait(session, "codex", thread, slot=worker.name)

        self.assertEqual((wait["owner_session"], wait["worker_name"]), (thread, "director"))
        self.assertEqual(wait["phase_instance_id"], opened["phase_instance_id"])
        self.assertEqual(wait["pass_instance_id"], opened["pass_instance_id"])
        self.assertEqual(wait["wait_attribution"], {"state": "WorkerPass"})

    def record_verify_named_wait(self, session: Path, family: str, caller: str, *, slot: str = "") -> dict[str, object]:
        directory = self.root / f"wait-files-{session.name}"
        directory.mkdir()
        script = shell_functions(SCRIPT.with_name("verify.sh"), "verify_helper", "phase_wait_start", "phase_wait_finish")
        script += ('\nPY=$1 PHASE_WAIT_RECORDER=$2 PHASE_WAIT_SESSION=$3 HOLD_WAIT_DIR=$4\n'
                   'phase_wait_start memory "Memory busy" "" supplied\n'
                   'export UNIT_NOW_EPOCH=1050\n'
                   'phase_wait_finish memory\n')
        environment = {**os.environ, "UNIT_HISTORY_DIR": str(self.history_dir),
                       "CONF_DIR": str(self.config_file.parent), "UNIT_NOW_EPOCH": "1030"}
        self.isolate_recorder_roots(environment)
        self.isolate_identity(environment)
        environment.update(UNIT_PHASE_ID="7", UNIT_TEAM_ROLE=slot, CLAUDE_PROBE_SESSION="0")
        environment["CODEX_THREAD_ID" if family == "codex" else "CLAUDE_CODE_SESSION_ID"] = caller
        result = subprocess.run(["bash", "-c", script, "bash", str(SCRIPT.parents[1] / "lib/py"),
                                 str(SCRIPT), str(session), str(directory)], env=environment,
                                capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        started, = self.phase_events(session.name, "wait_started")
        finished, = self.phase_events(session.name, "wait_finished")
        self.assertEqual(finished["wait_id"], started["wait_id"])
        self.assertEqual(finished["phase_instance_id"], started["phase_instance_id"])
        self.assertEqual(self.phase_events(session.name, "wait_not_recorded"), [])
        return started

    def test_external_wait_prefers_the_receiving_claude_directors_owner(self) -> None:
        _ = self.run_command("start-handoff-wait", "--production", "child", "--commit", "d" * 40, at=1020,
                             claude_session="receiving-director", codex_session="inherited-worker")
        report = cast(dict[str, object], json.loads(self.run_command("waits", at=1030)))
        wait, = cast(list[dict[str, object]], report["handoffs"])
        self.assertEqual(wait["owner_session"], "receiving-director")

    def test_checkpoint_refuses_a_hash_that_is_not_a_commit_and_records_a_real_commit(self) -> None:
        session = self.covered_wait_phase("checkpoint-commit-check")
        missing = "4d38667805cd7cdb0f8a0b8e2e6e1c4d3dc3e4f0"
        refused = self.run_failing_command("checkpoint", "--session-dir", str(session), "--phase", "6",
                                           "--commit", missing, at=1015)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(refused.stderr.splitlines(),
                         [f"checkpoint refused: {missing} is not a commit in {self.working_dir.resolve()}"])
        self.assertEqual(self.phase_events(session.name, "checkpoint"), [])
        commit = self.fixture_commit("real checkpoint")
        _ = subprocess.run(["git", "-C", str(self.working_dir), "tag", "-a", "annotated", "-m", "annotated", commit],
                           check=True, capture_output=True)
        tag = subprocess.run(["git", "-C", str(self.working_dir), "rev-parse", "annotated"],
                             check=True, capture_output=True, text=True).stdout.strip()
        self.assertNotEqual(tag, commit)
        refused = self.run_failing_command("checkpoint", "--session-dir", str(session), "--phase", "6",
                                           "--commit", tag, at=1018)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(refused.stderr.splitlines(),
                         [f"checkpoint refused: {tag} is not a commit in {self.working_dir.resolve()}"])
        recorded = self.run_command("checkpoint", "--session-dir", str(session), "--phase", "6", "--commit", commit, at=1020)
        checkpoints = self.phase_events(session.name, "checkpoint")
        self.assertEqual([(event["checkpoint_commit"], event["event_id"]) for event in checkpoints], [(commit, recorded)])
        repeated = self.run_command("checkpoint", "--session-dir", str(session), "--phase", "6", "--commit", commit, at=1025)
        self.assertEqual((repeated, len(self.phase_events(session.name, "checkpoint"))), (recorded, 1))

    def test_checkpoint_writes_one_local_file(self) -> None:
        run = self.covered_wait_phase("checkpoint-local", unit_owned=True)
        owner = self.read_state(run)[unit_runs.OWNER_FIELD]
        commit = self.fixture_commit("Local checkpoint")
        args = ("checkpoint", "--session-dir", str(run), "--phase", "6", "--commit", commit)
        event_id = self.run_command(*args, at=1020)
        self.assertEqual(self.run_command(*args, at=1030), event_id)
        state = self.root / "stall-watch"
        records, problems = checkpoint_store.read_all(state)
        self.assertEqual(problems, [])
        self.assertEqual(records, [checkpoint_store.Checkpoint(
            str(owner), "6", commit, 1020, self.working_dir.resolve() / ".git", event_id)])
        self.assertEqual(list((state / "checkpoints").glob("*.json")),
                         [checkpoint_store.checkpoint_path(state, str(owner), "6", commit)])
        self.assertEqual(len(self.phase_events(run.name, "checkpoint")), 1)

    def test_checkpoint_and_void_use_the_shared_recorder_lock(self) -> None:
        run = self.covered_wait_phase("checkpoint-shared-lock", unit_owned=True)
        commit = self.fixture_commit("Checkpoint with the shared lock")
        lock = pass_recorder.recorder_lock_path(run)
        target = run / "shared-recorder-lock"
        _ = lock.rename(target)
        lock.symlink_to(target)
        event_id = self.run_command("checkpoint", "--session-dir", str(run), "--phase", "6",
                                    "--commit", commit, at=1020)
        _ = self.run_command("void-checkpoint", "--session-dir", str(run), "--event-id", event_id,
                             "--reason", "Correct the checkpoint", at=1030)
        void, = self.phase_events(run.name, pass_recorder.CHECKPOINT_VOIDED)
        self.assertEqual(void["voided_event_id"], event_id)
        self.assertEqual(checkpoint_store.read_all(self.root / "stall-watch"), ([], []))

    def test_mac_checkpoint_records_history_without_a_stranded_file(self) -> None:
        run = self.covered_wait_phase("checkpoint-mac", unit_owned=True)
        commit = self.fixture_commit("Checkpoint on the Mac")
        with patch.object(progress_history, "platform", "darwin"):
            event_id = self.run_command("checkpoint", "--session-dir", str(run), "--phase", "6",
                                        "--commit", commit, at=1020)
        saved, = self.phase_events(run.name, "checkpoint")
        self.assertEqual((saved["event_id"], saved["checkpoint_commit"]), (event_id, commit))
        self.assertFalse((self.root / "stall-watch" / "checkpoints").exists())

    def test_checkpoint_succeeds_when_its_local_file_write_fails(self) -> None:
        run = self.covered_wait_phase("checkpoint-local-failure", unit_owned=True)
        state = self.root / "stall-watch"
        commit = self.fixture_commit("Checkpoint saved to history")
        args = ("checkpoint", "--session-dir", str(run), "--phase", "6", "--commit", commit)

        def fail_file(*_arguments: object) -> bool:
            saved, = self.phase_events(run.name, "checkpoint")
            self.assertEqual(saved["checkpoint_commit"], commit)
            raise OSError("The checkpoint file is unavailable")

        with patch.object(checkpoint_store, "save", side_effect=fail_file):
            event_id = self.run_command(*args, at=1020)
            self.assertEqual(self.last_recorder_stderr.splitlines(),
                             ["checkpoint file: The checkpoint file is unavailable"])
        self.assertEqual(checkpoint_store.read_all(state), ([], []))
        self.assertEqual(self.run_command(*args, at=1030), event_id)
        saved, = checkpoint_store.read_all(state)[0]
        self.assertEqual((saved.event_id, saved.time), (event_id, 1020))
        self.assertEqual(len(self.phase_events(run.name, "checkpoint")), 1)

    def test_checkpoint_accepts_a_run_history_without_a_start_event(self) -> None:
        run = self.covered_wait_phase("checkpoint-history", unit_owned=True)
        commit = self.fixture_commit("Checkpoint with a phase event")
        ledger = self.history_dir / "runs" / f"{run.name}.jsonl"
        lines = ledger.read_text().splitlines(keepends=True)
        _ = ledger.write_text("".join(lines[1:]))
        event_id = self.run_command("checkpoint", "--session-dir", str(run), "--phase", "6",
                                    "--commit", commit, at=1020)
        saved, = self.phase_events(run.name, "checkpoint")
        self.assertEqual((saved["event_id"], saved["checkpoint_commit"]), (event_id, commit))

    def test_void_and_drop_remove_only_their_local_checkpoint_files(self) -> None:
        run = self.covered_wait_phase("checkpoint-local-removal", unit_owned=True)
        state = self.root / "stall-watch"
        first = self.fixture_commit("First checkpoint")
        second = self.fixture_commit("Second checkpoint")
        args = ("checkpoint", "--session-dir", str(run), "--phase", "6", "--commit")
        event_id = self.run_command(*args, first, at=1020)
        other_id = self.run_command(*args, second, at=1030)
        self.assertEqual({record.event_id for record in checkpoint_store.read_all(state)[0]}, {event_id, other_id})
        _ = self.run_command("void-checkpoint", "--session-dir", str(run), "--event-id", event_id,
                             "--reason", "Correct the checkpoint", at=1040)
        saved, = checkpoint_store.read_all(state)[0]
        self.assertEqual(saved.event_id, other_id)
        self.assertTrue(checkpoint_store.save(state, saved._replace(phase="7", event_id="other-phase")))
        _ = self.run_command("drop-phase", "--session-dir", str(run), "--phase-id", "6",
                             "--reason", "Remove this phase", at=1050)
        remaining, = checkpoint_store.read_all(state)[0]
        self.assertEqual(remaining.phase, "7")

    def test_void_restores_the_repeat_checkpoint_only_after_the_phase_drop(self) -> None:
        run = self.covered_wait_phase("checkpoint-void-repeat", unit_owned=True)
        directory = self.root / "stall-watch"
        commit = self.fixture_commit("Repeat checkpoint")
        args = ("checkpoint", "--session-dir", str(run), "--phase", "6", "--commit", commit)
        void = ("void-checkpoint", "--session-dir", str(run), "--reason", "Correct the checkpoint", "--event-id")
        first = self.run_command(*args, at=1020)
        self.finish_numbered_phase(run, 1030, "--phase-id", "6")
        self.start_numbered_phase(run, "6", 1040)
        second = self.run_command(*args, at=1050)
        self.assertEqual([item.event_id for item in checkpoint_store.read_all(directory)[0]], [second])
        _ = self.run_command(*void, second, at=1060)
        self.assertEqual([item.event_id for item in checkpoint_store.read_all(directory)[0]], [first])
        _ = self.run_command("drop-phase", "--session-dir", str(run), "--phase-id", "6",
                             "--reason", "Remove this phase", at=1070)
        self.start_numbered_phase(run, "6", 1080)
        third = self.run_command(*args, at=1090)
        _ = self.run_command(*void, third, at=1100)
        self.assertEqual(checkpoint_store.read_all(directory), ([], []))

    def test_seed_restores_a_checkpoint_after_a_void_cannot_read_its_older_ledger(self) -> None:
        run = self.covered_wait_phase("checkpoint-unreadable-history", unit_owned=True)
        directory = self.root / "stall-watch"
        main = self.fixture_commit("Main")
        _ = subprocess.run(["git", "-C", str(self.working_dir), "update-ref", "refs/remotes/origin/main", main],
                           check=True, capture_output=True)
        commit = self.fixture_commit("Repeated checkpoint")
        latest = self.run_command("checkpoint", "--session-dir", str(run), "--phase", "6",
                                  "--commit", commit, at=1040)
        start = {**self.read_events(run.name)[0], "run_id": "earlier"}
        recorded, = self.phase_events(run.name, "checkpoint")
        earlier = {**recorded, "event_id": "earlier-checkpoint", "run_id": "earlier", "timestamp_epoch": 1020}
        ledger = self.history_dir / "runs" / "earlier.jsonl"
        _ = ledger.write_bytes(b"\xff")

        args = ("void-checkpoint", "--session-dir", str(run), "--event-id", latest,
                "--reason", "Correct the checkpoint")
        _ = self.run_command(*args, at=1050)
        self.assertIn("earlier.jsonl: incomplete history", self.last_recorder_stderr)
        self.assertEqual(checkpoint_store.read_all(directory), ([], []))

        _ = ledger.write_text("".join(json.dumps(event) + "\n" for event in (start, earlier)))
        with (patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.history_dir)}), redirect_stdout(io.StringIO())):
            self.assertEqual(stranded_checkpoints.seed(directory), 0)
        restored, = checkpoint_store.read_all(directory)[0]
        self.assertEqual(restored.event_id, "earlier-checkpoint")

    def test_checkpoint_repeat_rebuilds_a_file_from_an_event_without_a_repository(self) -> None:
        run = self.covered_wait_phase("checkpoint-before-upgrade", unit_owned=True)
        directory = self.root / "stall-watch"
        commit = self.fixture_commit("Checkpoint before the upgrade")
        args = ("checkpoint", "--session-dir", str(run), "--phase", "6", "--commit", commit)
        event_id = self.run_command(*args, at=1020)
        saved, = checkpoint_store.read_all(directory)[0]
        self.assertTrue(checkpoint_store.update(directory, saved, None))
        ledger = self.history_dir / "runs" / f"{run.name}.jsonl"
        events = self.read_events(run.name)
        event, = (row for row in events if row.get("event_id") == event_id)
        del event["checkpoint_repository"]
        _ = ledger.write_text("".join(json.dumps(row) + "\n" for row in events))

        self.assertEqual(self.run_command(*args, at=1030), event_id)
        self.assertEqual(checkpoint_store.read_all(directory), ([saved], []))
        self.assertEqual(len(self.phase_events(run.name, "checkpoint")), 1)

    def test_legacy_checkpoint_repeat_and_seed_verify_the_phase_checkout(self) -> None:
        run = self.covered_wait_phase("legacy-phase-checkpoint", unit_owned=True)
        checkout = self.root / "phase-checkout"
        _ = subprocess.run(["git", "init", "-qb", "main", str(checkout)], check=True, capture_output=True)
        baseline = commit_repository(checkout, "Phase baseline", allow_empty=True)
        for args in (("switch", "-qc", "phase"), ("update-ref", "refs/remotes/origin/main", baseline)):
            _ = subprocess.run(["git", "-C", str(checkout), *args], check=True, capture_output=True)
        commit = commit_repository(checkout, "Phase checkpoint", allow_empty=True)
        phase = phase_reservation.phase_directory(run, "6")
        phase.mkdir(parents=True, exist_ok=True)
        _ = (phase / phase_reservation.WORKTREE_FILE).write_text(f"{checkout}\n")
        _ = (phase / phase_reservation.BASELINE_FILE).write_text(f"{baseline}\n")
        args = ("checkpoint", "--session-dir", str(run), "--phase", "6", "--commit", commit)
        event_id = self.run_command(*args, at=1020)
        directory = self.root / "stall-watch"
        saved, = checkpoint_store.read_all(directory)[0]
        self.assertEqual(saved.repository, checkout / ".git")
        wrong = saved._replace(repository=self.working_dir / ".git", seen_tick=16)
        self.assertTrue(checkpoint_store.update(directory, saved, wrong))
        events = self.read_events(run.name)
        event, = (row for row in events if row.get("event_id") == event_id)
        del event["checkpoint_repository"]
        del event["session_dir"]
        event["working_dir"] = str(self.working_dir)
        ledger = self.history_dir / "runs" / f"{run.name}.jsonl"
        _ = ledger.write_text("".join(json.dumps(row) + "\n" for row in events))

        self.assertEqual(self.run_command(*args, at=1030), event_id)
        restored = saved._replace(seen_tick=16)
        self.assertEqual(checkpoint_store.read_all(directory), ([restored], []))
        self.assertTrue(checkpoint_store.update(directory, restored, None))
        member = staff.snapshot().by_id(staff.StaffId(saved.unit_id))
        assert member is not None
        active = replace(member, worktree=staff.PresentWorktree(remote.local_machine(), checkout))
        with (patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.history_dir)}),
              staff.supplied_snapshot(staff.StaffSnapshot((active,))),
              patch.object(unit_runs, "run_roots", return_value=(run.parent,)), redirect_stdout(io.StringIO())):
            self.assertEqual(stranded_checkpoints.seed(directory), 0)
        self.assertEqual(checkpoint_store.read_all(directory), ([saved], []))
        self.assertEqual(len(self.phase_events(run.name, "checkpoint")), 1)

    def test_checkpoint_checks_a_moved_working_dir_in_its_current_folder(self) -> None:
        session = self.start_run("moved-checkpoint", 1000, unit_owned=True)
        self.start_numbered_phase(session, "6", 1010)
        commit = self.fixture_commit("moved checkpoint")
        from scripts.worktree import worktree_records

        moved = self.root / "moved-worktree"
        _ = self.working_dir.rename(moved)
        with patch.object(worktree_records, "resolve_saved_path", return_value=moved):
            recorded = self.run_command("checkpoint", "--session-dir", str(session), "--phase", "6",
                                        "--commit", commit, at=1020)
        self.assertEqual([(event["checkpoint_commit"], event["event_id"])
                          for event in self.phase_events(session.name, "checkpoint")], [(commit, recorded)])

    def test_checkpoint_ignores_an_unreadable_override_for_a_commit_in_the_run_folder(self) -> None:
        session = self.start_run("unreadable-override-checkpoint", 1000, unit_owned=True)
        self.start_numbered_phase(session, "6", 1010)
        commit = self.fixture_commit("Checkpoint in the run folder")
        directory = phase_reservation.phase_directory(session, "6")
        directory.mkdir(parents=True, exist_ok=True)
        _ = (directory / phase_reservation.WORKTREE_FILE).write_bytes(b"\xff\n")

        recorded = self.run_command("checkpoint", "--session-dir", str(session), "--phase", "6",
                                    "--commit", commit, at=1020)
        event, = self.phase_events(session.name, "checkpoint")
        self.assertEqual((event["checkpoint_commit"], event["event_id"]), (commit, recorded))

    def test_checkpoint_checks_the_style_phase_worktree(self) -> None:
        self.check_style_phase_checkpoint(closed=False)

    def test_checkpoint_closed_checks_the_style_phase_worktree(self) -> None:
        self.check_style_phase_checkpoint(closed=True)

    def check_style_phase_checkpoint(self, *, closed: bool) -> None:
        session = self.start_run("style-checkpoint", 1000, unit_owned=True)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "6",
                             "--phase-title", "s3-declarations", at=1010)
        checkout = self.root / "style-phase-worktree"
        _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True, capture_output=True)
        baseline = commit_repository(checkout, "Style phase baseline", allow_empty=True)
        commit = commit_repository(checkout, "Style checkpoint", allow_empty=True)
        directory = phase_reservation.phase_directory(session, "6")
        directory.mkdir(parents=True, exist_ok=True)
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(f"{checkout}\n", encoding="utf-8")
        command = ("checkpoint", "--session-dir", str(session), "--phase-id", "6", "--commit", commit)
        if closed:
            self.finish_numbered_phase(session, 1012, "--phase-id", "6")
            command += ("--closed",)

        refused = self.run_failing_command(*command, at=1015)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(refused.stderr.splitlines(),
                         [f"checkpoint refused: {commit} is not a commit in {self.working_dir.resolve()}"])
        self.assertEqual(self.phase_events(session.name, "checkpoint"), [])

        _ = (directory / phase_reservation.BASELINE_FILE).write_text(f"{baseline}\n", encoding="utf-8")
        recorded = self.run_command(*command, at=1020)
        event, = self.phase_events(session.name, "checkpoint")
        self.assertEqual((event["checkpoint_commit"], event["event_id"]), (commit, recorded))

    def test_checkpoint_refuses_an_unrelated_repository_in_the_saved_worktree(self) -> None:
        session = self.start_run("unrelated-checkpoint", 1000, unit_owned=True)
        self.start_numbered_phase(session, "6", 1010)
        checkout = self.root / "unrelated-worktree"
        _ = subprocess.run(["git", "init", "-q", str(checkout)], check=True, capture_output=True)
        commit = commit_repository(checkout, "Unrelated checkpoint", allow_empty=True)
        baseline = self.fixture_commit("Phase baseline")
        directory = phase_reservation.phase_directory(session, "6")
        directory.mkdir(parents=True, exist_ok=True)
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(f"{checkout}\n", encoding="utf-8")
        _ = (directory / phase_reservation.BASELINE_FILE).write_text(f"{baseline}\n", encoding="utf-8")

        refused = self.run_failing_command("checkpoint", "--session-dir", str(session), "--phase", "6",
                                           "--commit", commit, at=1020)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(refused.stderr.splitlines(),
                         [f"checkpoint refused: {commit} is not a commit in {self.working_dir.resolve()}"])
        self.assertEqual(self.phase_events(session.name, "checkpoint"), [])

    def test_checkpoint_wait_matches_a_late_checkpoint_in_the_moved_worktree(self) -> None:
        session = self.start_run("moved-late-checkpoint", 1000, unit_owned=True)
        self.start_numbered_phase(session, "6", 1010)
        self.finish_numbered_phase(session, 1020, "--phase-id", "6")
        started, = self.phase_events(session.name, "phase_started")
        commit = self.fixture_commit("late checkpoint in moved worktree")
        row = unit_runs.run_owner(self.read_state(session), staff.snapshot())
        assert isinstance(row, staff.StaffRow)
        moved = self.root / "moved-worktree"
        _ = self.working_dir.rename(moved)
        _ = staff.set_worktree(row.id, staff.PresentWorktree(remote.local_machine(), moved), expected=row.worktree)
        from scripts.worktree import worktree_records

        with patch.object(worktree_records, "resolve_saved_path", return_value=moved):
            _ = self.run_command("checkpoint", "--session-dir", str(session), "--closed",
                                 "--phase-id", "6", "--commit", commit, at=1030)
        checkpoint, = self.phase_events(session.name, "checkpoint")
        self.assertEqual(checkpoint["working_dir"], str(moved))
        self.assertEqual(started["working_dir"], str(self.working_dir))
        wait_id = self.run_command("start-checkpoint-wait", "--commit", commit, "--working-dir", str(moved),
                                   "--phase-id", "6", "--owner-session", "receiver", at=1040)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1050)))
        wait, = cast(list[dict[str, object]], report["waits"])
        self.assertEqual((wait["wait_id"], wait["run_id"], wait["phase_instance_id"], wait["working_dir"]),
                         (wait_id, session.name, started["phase_instance_id"], str(moved)))
        with patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.history_dir)}):
            old_path = progress_history.resolve_checkpoint(commit, self.working_dir, "6")
        self.assertIsInstance(old_path, progress_history.UnresolvedWaitAttribution)

    def test_checkpoint_wait_records_unresolved_attribution_for_an_invalid_stored_path(self) -> None:
        session = self.covered_wait_phase("invalid-checkpoint-path")
        self.finish_numbered_phase(session, 1020, "--phase-id", "6")
        commit = self.fixture_commit("checkpoint with invalid path")
        _ = self.run_command("checkpoint", "--session-dir", str(session), "--closed",
                             "--phase-id", "6", "--commit", commit, at=1030)
        events = self.read_events(session.name)
        checkpoint = events[-1]
        self.assertEqual(checkpoint["event_type"], "checkpoint")
        checkpoint["working_dir"] = str(self.working_dir) + "\0"
        history = self.history_dir / "runs" / f"{session.name}.jsonl"
        _ = history.write_text("".join(json.dumps(event) + "\n" for event in events))

        wait_id = self.run_command("start-checkpoint-wait", "--commit", commit, "--working-dir", str(self.working_dir),
                                   "--phase-id", "6", "--owner-session", "receiver", at=1040)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1050)))
        self.assertEqual(report["waits"], [])
        missing, = cast(list[dict[str, object]], report["missing"])
        self.assertEqual(missing["wait_id"], wait_id)
        self.assertEqual(missing["wait_record_state"],
                         {"state": "NotRecorded", "reason": f"checkpoint {commit} has 1 records and 0 valid phase matches"})

    def test_checkpoint_checks_the_saved_phase_worktree_when_the_old_folder_remains(self) -> None:
        session = self.start_run("transferred-checkpoint", 1000, unit_owned=True)
        self.start_numbered_phase(session, "6", 1010)
        current = self.root / "transferred-worktree"
        _ = subprocess.run(["git", "init", "-q", str(current)], check=True, capture_output=True)
        baseline = commit_repository(current, "Transferred phase baseline", allow_empty=True)
        commit = commit_repository(current, "transferred checkpoint", allow_empty=True)
        directory = phase_reservation.phase_directory(session, "6")
        directory.mkdir(parents=True, exist_ok=True)
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(f"{current}\n")
        _ = (directory / phase_reservation.BASELINE_FILE).write_text(f"{baseline}\n")
        recorded = self.run_command("checkpoint", "--session-dir", str(session), "--phase", "6", "--commit", commit, at=1020)
        self.assertEqual([(event["checkpoint_commit"], event["event_id"])
                          for event in self.phase_events(session.name, "checkpoint")], [(commit, recorded)])
        missing = "4d38667805cd7cdb0f8a0b8e2e6e1c4d3dc3e4f0"
        refused = self.run_failing_command("checkpoint", "--session-dir", str(session), "--phase", "6",
                                           "--commit", missing, at=1025)
        folders = f"{self.working_dir.resolve()} or {current}"
        self.assertEqual(refused.stderr.splitlines(), [f"checkpoint refused: {missing} is not a commit in {folders}"])

    def test_checkpoint_without_a_phase_started_event_checks_the_current_directory(self) -> None:
        session = self.covered_wait_phase("checkpoint-current-directory")
        history = self.history_dir / "runs" / f"{session.name}.jsonl"
        _ = history.write_text("".join(line + "\n" for line in history.read_text().splitlines()
                                       if '"event_type":"phase_started"' not in line))
        state_file = session / plan_history.STATE_FILENAME
        state = cast(dict[str, object], json.loads(state_file.read_text()))
        state["working_dir"] = ""
        _ = state_file.write_text(json.dumps(state))
        current = self.root / "current-directory"
        _ = subprocess.run(["git", "init", "-q", str(current)], check=True, capture_output=True)
        commit = commit_repository(current, "current directory checkpoint", allow_empty=True)
        refused = self.run_failing_command("checkpoint", "--session-dir", str(session), "--phase", "6",
                                           "--commit", commit, at=1015)
        self.assertEqual(refused.stderr.splitlines(), [f"checkpoint refused: {commit} is not a commit in {Path.cwd()}"])
        with chdir(current):
            recorded = self.run_command("checkpoint", "--session-dir", str(session), "--phase", "6",
                                        "--commit", commit, at=1020)
        self.assertEqual([(event["checkpoint_commit"], event["event_id"])
                          for event in self.phase_events(session.name, "checkpoint")], [(commit, recorded)])

    def test_checkpoint_closed_records_both_phases_and_uses_the_newest_instance(self) -> None:
        session = self.covered_wait_phase("closed-checkpoints")
        for phase_id, at in (("s4-coverage", 1020), ("s4-coverage", 1040), ("s4-sites-regex", 1060)):
            self.start_numbered_phase(session, phase_id, at)
            self.finish_numbered_phase(session, at + 5, "--phase-id", phase_id)
        state_file = session / unit_runs.STATE_FILE
        state_before = state_file.read_bytes()
        finished = {event["phase_id"]: event for event in self.phase_events(session.name, "phase_finished")}
        history_report = load_phases(self.read_events(session.name))
        with patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.history_dir)}):
            for phase_id, at in (("s4-coverage", 1080), ("s4-sites-regex", 1090)):
                with self.subTest(phase_id=phase_id):
                    commit = self.fixture_commit(phase_id)
                    phase_args = ("--session-dir", str(session), "--phase", phase_id)
                    timeline = self.run_command("timeline", *phase_args, at=at)
                    trial = self.run_command("review-trial", *phase_args, at=at)
                    command = ("checkpoint", "--session-dir", str(session), "--closed",
                               "--phase-id", phase_id, "--commit", commit)
                    recorded = self.run_command(*command, at=at)
                    event = self.read_events(session.name)[-1]
                    end = finished[phase_id]
                    self.assertEqual((event["event_type"], event["event_id"], event["checkpoint_commit"]),
                                     ("checkpoint", recorded, commit))
                    for field in ("phase_id", "phase_instance_id", "phase_title", "phase_started_at"):
                        self.assertEqual(event[field], end[field])
                    self.assertEqual(event["timestamp_epoch"], at)
                    history = self.history_dir / "runs" / f"{session.name}.jsonl"
                    before = history.read_bytes()
                    self.assertEqual(self.run_command(*command, at=at + 1), recorded)
                    self.assertEqual(history.read_bytes(), before)
                    resolved = progress_history.resolve_checkpoint(commit, self.working_dir, phase_id)
                    assert isinstance(resolved, progress_history.ResolvedCheckpointPhase), resolved
                    self.assertEqual(resolved.identity["event_id"], recorded)
                    self.assertEqual(self.run_command("timeline", *phase_args, at=at), timeline)
                    self.assertEqual(self.run_command("review-trial", *phase_args, at=at), trial)
        self.assertEqual(load_phases(self.read_events(session.name)), history_report)
        self.assertEqual(self.open_phase_ids(session), ["6"])
        self.assertEqual(state_file.read_bytes(), state_before)

    def test_checkpoint_closed_refuses_invalid_requests(self) -> None:
        session = self.covered_wait_phase("closed-checkpoint-refusals")
        self.start_numbered_phase(session, "7", 1020)
        self.finish_numbered_phase(session, 1030, "--phase-id", "7")
        self.start_numbered_phase(session, "7", 1040)
        self.start_numbered_phase(session, "8", 1050)
        self.finish_numbered_phase(session, 1060, "--phase-id", "8")
        commit = self.fixture_commit("real checkpoint")
        missing = "4d38667805cd7cdb0f8a0b8e2e6e1c4d3dc3e4f0"
        for phase_args, value, message in (
            ((), commit, "checkpoint --closed requires --phase-id"),
            (("--phase-id", "7"), commit, "Phase 7 is open. Use checkpoint without --closed."),
            (("--phase-id", "9"), commit, "Phase 9 has no finished instance"),
            (("--phase-id", "8"), commit[:7], "checkpoint requires a full commit hash"),
            (("--phase-id", "8"), missing, f"checkpoint refused: {missing} is not a commit in {self.working_dir}"),
        ):
            with self.subTest(message=message):
                result = self.run_failing_command("checkpoint", "--session-dir", str(session), "--closed",
                                                  *phase_args, "--commit", value, at=1070)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stderr.splitlines(), [message])
        self.assertEqual(self.phase_events(session.name, "checkpoint"), [])

    def test_void_in_one_run_leaves_another_runs_checkpoint_of_the_same_commit(self) -> None:
        first = self.covered_wait_phase("void-run-a")
        second = self.covered_wait_phase("void-run-b")
        commit = self.fixture_commit("shared checkpoint")
        voided = self.run_command("checkpoint", "--session-dir", str(first), "--phase", "6", "--commit", commit, at=1015)
        kept = self.run_command("checkpoint", "--session-dir", str(second), "--phase", "6", "--commit", commit, at=1016)
        with patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.history_dir)}):
            ambiguous = progress_history.resolve_checkpoint(commit, self.working_dir, "6")
            assert isinstance(ambiguous, progress_history.UnresolvedWaitAttribution)
            self.assertEqual(ambiguous.reason, f"checkpoint {commit} has 2 records and 2 valid phase matches")
            self.assertCountEqual([item["run_id"] for item in ambiguous.candidates], [first.name, second.name])
        _ = self.run_command("void-checkpoint", "--session-dir", str(first), "--event-id", voided,
                             "--reason", "recorded in the wrong run", at=1020)
        with patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.history_dir)}):
            events = progress_history.load_events({"checkpoint"})[0]
            self.assertEqual(progress_history.resolve_checkpoint(commit, self.working_dir, "6"),
                             progress_history.ResolvedCheckpointPhase(events[0]))
        self.assertEqual([(event["event_id"], event["run_id"]) for event in events], [(kept, second.name)])

    def test_checkpoint_lookup_counts_unreadable_rows_with_unknown_or_selected_types(self) -> None:
        session = self.covered_wait_phase("filtered-checkpoint")
        commit = self.fixture_commit("filtered checkpoint")
        _ = self.run_command("checkpoint", "--session-dir", str(session), "--phase", "6", "--commit", commit, at=1015)
        path = self.history_dir / "runs" / f"{session.name}.jsonl"
        with patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.history_dir)}):
            checkpoint = progress_history.load_events({"checkpoint"})[0][0]
            expected = progress_history.ResolvedCheckpointPhase(checkpoint)
            self.assertEqual(progress_history.resolve_checkpoint(commit, self.working_dir, "6"), expected)
            with path.open("a") as output:
                _ = output.write('{"event_type":"pass_started",\n')
            self.assertEqual(progress_history.resolve_checkpoint(commit, self.working_dir, "6"), expected)
            original = path.read_text()
            for row in ('{"event_type":"checkpoint",', f'{{"checkpoint_commit":"{commit}","event_type":"check'):
                with self.subTest(row=row):
                    _ = path.write_text(original + row + "\n")
                    refused = progress_history.resolve_checkpoint(commit, self.working_dir, "6")
                    assert isinstance(refused, progress_history.UnresolvedWaitAttribution)
                    reason = f"checkpoint {commit} has 1 records and 1 valid phase matches; 1 unreadable history rows"
                    self.assertEqual(refused.reason, reason)
                    self.assertEqual([item["checkpoint_commit"] for item in refused.candidates], [commit])

    def test_void_checkpoint_hides_the_wrong_checkpoint_from_every_reader(self) -> None:
        session = self.covered_wait_phase("void-checkpoint")
        history = self.history_dir / "runs" / f"{session.name}.jsonl"
        wrong = self.fixture_commit("wrong checkpoint")
        _ = self.run_command("checkpoint", "--session-dir", str(session), "--phase", "6", "--commit", wrong, at=1015)
        wrong_id = str(self.phase_events(session.name, "checkpoint")[0]["event_id"])
        run_events = cast(Callable[[dict[str, object]], list[dict[str, object]]], vars(progress_history)["_run_events"])

        def checkpoint_ids() -> dict[str, list[str]]:
            """The checkpoint event ids each reader of checkpoint events sees."""
            with patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.history_dir)}):
                producers = change_review.checkpoint_producers(staff.initial_snapshot())
                readers = {
                    "load_events": progress_history.load_events({"checkpoint"})[0],
                    "load_events_all": progress_history.load_events()[0],
                    "events_for_worktrees": progress_history.events_for_worktrees(
                        (self.working_dir,), frozenset({"checkpoint"})),
                    "run_events": run_events({"history_file": str(history)}),
                    "read_run_events": plan_history.read_run_events(history),
                }
            ids = {name: [str(event["event_id"]) for event in events if event.get("event_type") == "checkpoint"]
                   for name, events in readers.items()}
            ids["checkpoint_producers"] = [wrong_id] if wrong in producers else []
            sent = unit_phases.phase_sent_work(plan_history.read_run_events(history))
            ids["phase_sent_work"] = [wrong_id] if isinstance(sent, unit_phases.SentCommit) and sent.commit == wrong else []
            return ids

        def resolved(commit: str) -> bool:
            with patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.history_dir)}):
                found = progress_history.resolve_checkpoint(commit, self.working_dir, "6")
            return isinstance(found, progress_history.ResolvedCheckpointPhase)

        self.assertTrue(all(ids == [wrong_id] for ids in checkpoint_ids().values()), checkpoint_ids())
        self.assertTrue(resolved(wrong))
        before = history.read_bytes()
        _ = self.run_command("void-checkpoint", "--session-dir", str(session), "--event-id", wrong_id,
                             "--reason", "hash names no commit", at=1020)
        after = history.read_bytes()
        self.assertTrue(after.startswith(before))
        appended = [cast(dict[str, object], json.loads(line)) for line in after[len(before):].decode().splitlines()]
        self.assertEqual([(event["event_type"], event["voided_event_id"], event["reason"], event["phase_id"])
                          for event in appended],
                         [("checkpoint_voided", wrong_id, "hash names no commit", "6")])
        self.assertTrue(all(ids == [] for ids in checkpoint_ids().values()), checkpoint_ids())
        self.assertFalse(resolved(wrong))
        right = self.fixture_commit("right checkpoint")
        _ = self.run_command("checkpoint", "--session-dir", str(session), "--phase", "6", "--commit", right, at=1030)
        self.assertTrue(resolved(right))
        _ = self.run_command("checkpoint", "--session-dir", str(session), "--phase", "6", "--commit", wrong, at=1040)
        self.assertEqual([event["checkpoint_commit"] for event in self.phase_events(session.name, "checkpoint")],
                         [wrong, right, wrong])

    def test_void_checkpoint_refuses_unknown_non_checkpoint_repeated_and_unexplained_voids(self) -> None:
        session = self.covered_wait_phase("void-refusals")
        history = self.history_dir / "runs" / f"{session.name}.jsonl"
        commit = self.fixture_commit("voided once")
        _ = self.run_command("checkpoint", "--session-dir", str(session), "--phase", "6", "--commit", commit, at=1015)
        checkpoint_id = str(self.phase_events(session.name, "checkpoint")[0]["event_id"])
        started_id = str(self.phase_events(session.name, "phase_started")[0]["event_id"])
        _ = self.run_command("void-checkpoint", "--session-dir", str(session), "--event-id", checkpoint_id,
                             "--reason", "wrong phase", at=1020)
        recorded = history.read_bytes()
        for event_id, reason, refusal in (
            ("no-such-event", "typo", "void-checkpoint refused: event no-such-event is not in this run"),
            (started_id, "not a checkpoint",
             f"void-checkpoint refused: event {started_id} is a phase_started event, not a checkpoint"),
            (checkpoint_id, "again", f"void-checkpoint refused: checkpoint {checkpoint_id} is already voided"),
            (checkpoint_id, "  ", "void-checkpoint requires a reason"),
        ):
            with self.subTest(refusal=refusal):
                refused = self.run_failing_command("void-checkpoint", "--session-dir", str(session),
                                                   "--event-id", event_id, "--reason", reason, at=1030)
                self.assertNotEqual(refused.returncode, 0)
                self.assertEqual(refused.stderr.splitlines(), [refusal])
                self.assertEqual(history.read_bytes(), recorded)

    def test_phase_finish_marks_an_external_gate_unclosed_and_preserves_later_gate_completion(self) -> None:
        session = self.covered_wait_phase("external-close")
        commit = self.fixture_commit("external close")
        _ = self.run_command("checkpoint", "--session-dir", str(session), "--phase", "6", "--commit", commit, at=1015)
        first = self.run_command("start-checkpoint-wait", "--commit", commit, "--working-dir", str(self.working_dir),
                                 "--phase-id", "6", "--owner-session", "receiver", at=1020)
        _ = self.run_command("finish-phase", "--session-dir", str(session), "--status", "completed", at=1030)
        _ = self.run_command("finish-external-wait", "--wait-id", first, at=1040)
        second = self.run_command("start-checkpoint-wait", "--commit", commit, "--working-dir", str(self.working_dir),
                                  "--phase-id", "6", "--owner-session", "receiver", at=1050)
        _ = self.run_command("finish-external-wait", "--wait-id", second, at=1060)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1070)))
        waits = {str(wait["wait_id"]): wait for wait in cast(list[dict[str, object]], report["waits"])}
        self.assertEqual(waits[first]["wait_end"], {"state": "Unclosed"})
        self.assertEqual(waits[second]["wait_end"], {"state": "Finished", "at": "1970-01-01T00:17:40.000+00:00", "epoch": 1060})

    def test_external_start_serializes_with_phase_finish_publication(self) -> None:
        session = self.covered_wait_phase("external-interleave")
        commit = self.fixture_commit("external interleave")
        _ = self.run_command("checkpoint", "--session-dir", str(session), "--phase", "6", "--commit", commit, at=1015)
        environment = {**os.environ, "UNIT_HISTORY_DIR": str(self.history_dir), "UNIT_NOW_EPOCH": "1030",
                       "CONF_DIR": str(Path(self.config_file).parent)}
        self.isolate_recorder_roots(environment)
        self.isolate_identity(environment)
        finish_program = '''import sys
from unittest.mock import patch
from scripts.direct import progress_history as recorder
append = recorder._append_event
def publication(state, event):
    if event.get("event_type") == "phase_finished":
        print("publishing", flush=True)
        sys.stdin.readline()
    append(state, event)
sys.argv = ["progress_history.py", *sys.argv[1:]]
with patch.object(recorder, "_append_event", publication):
    recorder.main()
'''
        start_program = '''import fcntl, sys
from unittest.mock import patch
from scripts.direct import progress_history as recorder
flock = fcntl.flock
def admission(fd, operation):
    if operation == fcntl.LOCK_EX:
        try:
            flock(fd, operation | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            print("blocked", flush=True)
    flock(fd, operation)
sys.argv = ["progress_history.py", *sys.argv[1:]]
with patch.object(fcntl, "flock", admission):
    recorder.main()
'''
        finish: subprocess.Popen[str] = subprocess.Popen([str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", finish_program, "finish-phase", "--session-dir", str(session),
                                   "--status", "completed"], env=environment, text=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: finish.kill() if finish.poll() is None else None)
        if finish.stdout is None:
            raise AssertionError("finish fixture has no output pipe")
        finish_output = cast(TextIO, finish.stdout)
        self.assertTrue(select.select([finish_output], [], [], TEST_HANG_GUARD_SECS)[0], "finish never reaches publication")
        self.assertEqual(finish_output.readline().strip(), "publishing")
        start: subprocess.Popen[str] = subprocess.Popen([str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), "-c", start_program, "start-checkpoint-wait", "--commit", commit,
                                  "--working-dir", str(self.working_dir), "--phase-id", "6", "--owner-session", "receiver"],
                                 env=environment, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: start.kill() if start.poll() is None else None)
        try:
            if start.stdout is None:
                raise AssertionError("start fixture has no output pipe")
            start_output = cast(TextIO, start.stdout)
            self.assertTrue(select.select([start_output], [], [], TEST_HANG_GUARD_SECS)[0], "external start never attempts admission")
            self.assertEqual(start_output.readline().strip(), "blocked")
        finally:
            finished_out, finished_errors = finish.communicate("release\n", timeout=TEST_HANG_GUARD_SECS)
        started_out, started_errors = start.communicate(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(finish.returncode, 0, finished_out + finished_errors)
        self.assertEqual(start.returncode, 0, started_out + started_errors)
        wait_id = started_out.strip()
        _ = self.run_command("finish-external-wait", "--wait-id", wait_id, at=1050)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1060)))
        wait, = cast(list[dict[str, object]], report["waits"])
        self.assertEqual(cast(dict[str, object], wait["wait_end"])["state"], "Finished")

    def test_capacity_waits_keep_session_and_unit_holders_in_observation_order(self) -> None:
        name = "capacity-holders"
        session = self.covered_wait_phase(name)
        kinds = (("WaitingForQuotaRefusal", "account", "account-a"),
                 ("WaitingForMemoryOrSlot", "memory", "build-pool"),
                 ("ReadyWithoutCapacity", "slot", "worker-2"))
        expected: dict[str, list[dict[str, object]]] = {}
        for kind, resource_kind, resource in kinds:
            for first_is_session in (True, False):
                with self.subTest(kind=kind, first_is_session=first_is_session):
                    owners = (("--holder-session", "other-session", {"state": "SessionHolder", "session_id": "other-session"}),
                              ("--holder-unit", "other", {"state": "UnitHolder", "unit": "other"}))
                    first, second = owners if first_is_session else tuple(reversed(owners))
                    wait_id = self.run_command("start-wait", "--session-dir", str(session), "--kind", kind,
                        "--owner-session", "waiting-session", "--holder-resource-kind", resource_kind,
                        "--holder-resource", resource, first[0], first[1], at=1020)
                    started = self.read_events(name)[-1]
                    _ = self.run_command("wait-holder", "--session-dir", str(session), "--wait-id", wait_id,
                        "--holder-resource-kind", resource_kind, "--holder-resource", resource + "-next",
                        second[0], second[1], at=1030)
                    changed = self.read_events(name)[-1]
                    self.assertEqual(changed["event_type"], "wait_holder_seen")
                    for field in ("wait_id", "owner_session", "wait_attribution", "phase_instance_id", "run_id"):
                        self.assertEqual(changed[field], started[field])
                    report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1031)))
                    current = next(wait for wait in cast(list[dict[str, object]], report["waits"]) if wait["wait_id"] == wait_id)
                    self.assertEqual(current["wait_end"], {"state": "Open"})
                    expected[wait_id] = [
                        {"at": datetime.fromtimestamp(at, UTC).isoformat(timespec="milliseconds"), "epoch": at,
                         "holder": {"state": "NamedHolder", "resource_kind": resource_kind,
                                    "resource": held_resource, "holder": owner}}
                        for at, held_resource, owner in ((1020, resource, first[2]), (1030, resource + "-next", second[2]))
                    ]
                    self.assertEqual(current["holders"], expected[wait_id])
                    _ = self.run_command("finish-wait", "--session-dir", str(session), "--wait-id", wait_id, at=1040)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1050)))
        waits = cast(list[dict[str, object]], report["waits"])
        self.assertEqual(len(waits), 6)
        for wait in waits:
            self.assertEqual(wait["holders"], expected[str(wait["wait_id"])])
            self.assertEqual(wait["owner_session"], "waiting-session")
            self.assertEqual(cast(dict[str, object], wait["wait_end"])["epoch"], 1040)

        member = fixture_member("producer", name="staff-holder")
        native = fixture_runtime_id("current-holder-conversation")
        member = staff.update_current_session(member.current_session, staff.StaffId(native))
        holds = self.root / "fixed-holds"
        holds.mkdir()
        _ = (holds / member.id).write_text(json.dumps({"holder": member.name, "for": "history checks",
            "since": datetime.now(UTC).isoformat(), "release_eta": "unknown"}))
        script = shell_functions(SCRIPT.with_name("verify.sh"), "verify_helper", "phase_wait_holder_flags")
        script += '\nPY=$1 PHASE_WAIT_RECORDER=$2 BUILD_HOLD_DIR=$3\nphase_wait_holder_flags hold\n'
        environment = {**os.environ, "CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": "",
                       "UNIT_RUN_DIR": "", "UNIT_SESSION_DIR": "", "PLAN_DELEGATE_BOARD_DIR": "",
                       "PLAN_DELEGATE_SESSION_DIR": ""}
        result = subprocess.run(["bash", "-c", script, "bash", str(SCRIPT.parents[1] / "lib/py"),
                                 str(SCRIPT), str(holds)], env=environment, capture_output=True, text=True,
                                timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        flags = result.stdout.splitlines()
        wait_id = self.run_command("start-wait", "--session-dir", str(session), "--kind", "ReadyWithoutCapacity",
                                   *flags, at=1060)
        started = self.read_events(name)[-1]
        self.assertEqual(started["holder"], {"state": "NamedHolder", "resource_kind": "slot", "resource": "natedev",
                                          "holder": {"state": "SessionHolder", "session_id": native}})
        _ = self.run_command("finish-wait", "--session-dir", str(session), "--wait-id", wait_id, at=1070)

    def test_unnamed_holder_is_explicit_and_can_follow_a_named_holder(self) -> None:
        session = self.covered_wait_phase("unnamed-holder")
        wait_id = self.run_command("start-wait", "--session-dir", str(session), "--kind", "ReadyWithoutCapacity", at=1020)
        _ = self.run_command("wait-holder", "--session-dir", str(session), "--wait-id", wait_id,
                             "--holder-resource-kind", "slot", "--holder-resource", "slot-a", "--holder-unit", "unit-a", at=1030)
        _ = self.run_command("wait-holder", "--session-dir", str(session), "--wait-id", wait_id, at=1040)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1050)))
        wait, = cast(list[dict[str, object]], report["waits"])
        holders = cast(list[dict[str, object]], wait["holders"])
        self.assertEqual([entry["epoch"] for entry in holders], [1020, 1030, 1040])
        self.assertEqual([entry["holder"] for entry in holders], [
            {"state": "HolderNotNamed", "reason": "producer named no holder"},
            {"state": "NamedHolder", "resource_kind": "slot", "resource": "slot-a",
             "holder": {"state": "UnitHolder", "unit": "unit-a"}},
            {"state": "HolderNotNamed", "reason": "producer named no holder"}])

    def test_incomplete_or_blank_holder_flags_are_refused_without_writing_history(self) -> None:
        name = "invalid-holder-flags"
        session = self.covered_wait_phase(name)
        wait_id = self.run_command("start-wait", "--session-dir", str(session), "--kind", "ReadyWithoutCapacity", at=1020)
        before = self.read_events(name)
        invalid = (
            ("--holder-resource-kind", "slot"), ("--holder-resource", "slot-a"), ("--holder-session", "session-a"),
            ("--holder-unit", "unit-a"), ("--holder-resource-kind", "slot", "--holder-resource", "slot-a"),
            ("--holder-resource-kind", "slot", "--holder-unit", "unit-a"),
            ("--holder-resource", "slot-a", "--holder-session", "session-a"),
            ("--holder-resource-kind", "slot", "--holder-resource", "slot-a", "--holder-session", "a", "--holder-unit", "b"),
            ("--holder-resource-kind", "slot", "--holder-resource", " ", "--holder-session", "a"),
            ("--holder-resource-kind", "slot", "--holder-resource", "slot-a", "--holder-session", ""),
            ("--holder-resource-kind", "slot", "--holder-resource", "slot-a", "--holder-unit", " "),
            ("--holder-resource-kind", "disk", "--holder-resource", "disk-a", "--holder-unit", "unit-a"),
        )
        for flags in invalid:
            for verb, selector in (("start-wait", ("--kind", "ReadyWithoutCapacity")), ("wait-holder", ("--wait-id", wait_id))):
                with self.subTest(flags=flags, verb=verb):
                    result = self.run_failing_command(verb, "--session-dir", str(session), *selector, *flags, at=1030)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(self.read_events(name), before)

    def test_holder_flags_are_refused_for_noncapacity_waits(self) -> None:
        name = "noncapacity-holder"
        session = self.covered_wait_phase(name)
        flags = ("--holder-resource-kind", "slot", "--holder-resource", "slot-a", "--holder-session", "session-a")
        for kind in ("WaitingForUser", "WaitingForSupplier", "WaitingForMergeGate"):
            with self.subTest(kind=kind):
                wait_id = self.run_command("start-wait", "--session-dir", str(session), "--kind", kind, at=1020)
                before = self.read_events(name)
                for verb, selector in (("start-wait", ("--kind", kind)), ("wait-holder", ("--wait-id", wait_id))):
                    result = self.run_failing_command(verb, "--session-dir", str(session), *selector, *flags, at=1030)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual(self.read_events(name), before)

    def test_holder_update_refuses_closed_unknown_and_unclosed_waits(self) -> None:
        name = "closed-holder"
        session = self.covered_wait_phase(name)
        finished = self.run_command("start-wait", "--session-dir", str(session), "--kind", "WaitingForQuotaRefusal", at=1020)
        unclosed = self.run_command("start-wait", "--session-dir", str(session), "--kind", "WaitingForMemoryOrSlot", at=1021)
        _ = self.run_command("finish-wait", "--session-dir", str(session), "--wait-id", finished, at=1030)
        _ = self.run_command("finish-phase", "--session-dir", str(session), "--status", "completed", at=1040)
        before = self.read_events(name)
        for wait_id in (finished, unclosed, "not-recorded"):
            with self.subTest(wait_id=wait_id):
                result = self.run_failing_command("wait-holder", "--session-dir", str(session), "--wait-id", wait_id,
                    "--holder-resource-kind", "account", "--holder-resource", "account-a", "--holder-unit", "unit-a", at=1050)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(self.read_events(name), before)

    def test_history_before_holder_support_reports_unknown_holder_and_keeps_new_observations(self) -> None:
        name = "old-holder-history"
        session = self.covered_wait_phase(name)
        wait_id = self.run_command("start-wait", "--session-dir", str(session), "--kind", "WaitingForQuotaRefusal", at=1020)
        events = [{key: value for key, value in event.items() if key != "holder"} for event in self.read_events(name)]
        path = self.history_dir / "runs" / f"{name}.jsonl"
        _ = path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1030)))
        wait, = cast(list[dict[str, object]], report["waits"])
        expected: list[dict[str, object]] = [{"at": "1970-01-01T00:17:00.000+00:00", "epoch": 1020,
                                            "holder": {"state": "HolderNotNamed", "reason": "recorded before holders"}}]
        self.assertEqual(wait["holders"], expected)
        _ = self.run_command("wait-holder", "--session-dir", str(session), "--wait-id", wait_id,
            "--holder-resource-kind", "account", "--holder-resource", "account-a", "--holder-session", "session-a", at=1040)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1050)))
        wait, = cast(list[dict[str, object]], report["waits"])
        holders = cast(list[dict[str, object]], wait["holders"])
        self.assertEqual(holders[:1], expected)
        self.assertEqual(holders[1]["epoch"], 1040)
        self.assertEqual(holders[1]["holder"], {"state": "NamedHolder", "resource_kind": "account", "resource": "account-a",
                                             "holder": {"state": "SessionHolder", "session_id": "session-a"}})

    def assert_terminal_holder_is_classified(self, terminal_type: str) -> None:
        for keep_start in (False, True):
            with self.subTest(terminal_type=terminal_type, keep_start=keep_start):
                name = f"terminal-holder-{terminal_type}-{keep_start}"
                session = self.covered_wait_phase(name)
                wait_id = self.run_command("start-wait", "--session-dir", str(session),
                    "--kind", "WaitingForQuotaRefusal", "--holder-resource-kind", "account",
                    "--holder-resource", "account-a", "--holder-session", "session-a", at=1020)
                if terminal_type == "wait_unclosed":
                    _ = self.run_command("finish-phase", "--session-dir", str(session), "--status", "completed", at=1030)
                else:
                    _ = self.run_command("finish-wait", "--session-dir", str(session), "--wait-id", wait_id, at=1030)
                events = [event for event in self.read_events(name)
                          if keep_start or event.get("event_type") != "wait_started"]
                terminal, = [event for event in events if event.get("event_type") == terminal_type]
                terminal["holder"] = []
                path = self.history_dir / "runs" / f"{name}.jsonl"
                _ = path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
                report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1040)))
                wait, = cast(list[dict[str, object]], report["waits"])
                holders = cast(list[dict[str, object]], wait["holders"])
                self.assertEqual(holders[-1], {"at": "1970-01-01T00:17:10.000+00:00", "epoch": 1030,
                    "holder": {"state": "MalformedHolder", "reason": "holder must be an object", "raw_value": []}})
                self.assertEqual(len(holders), 2 if keep_start else 1)
                if not keep_start:
                    del terminal["holder"]
                    _ = path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
                    report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1040)))
                    wait, = cast(list[dict[str, object]], report["waits"])
                    observation, = cast(list[dict[str, object]], wait["holders"])
                    self.assertEqual(observation["holder"],
                        {"state": "HolderNotNamed", "reason": "recorded before holders"})

    def test_finished_wait_keeps_its_malformed_holder_with_or_without_a_start_row(self) -> None:
        self.assert_terminal_holder_is_classified("wait_finished")

    def test_unclosed_wait_keeps_its_malformed_holder_with_or_without_a_start_row(self) -> None:
        self.assert_terminal_holder_is_classified("wait_unclosed")

    def test_nonobject_holder_is_malformed_and_keeps_its_stored_value(self) -> None:
        for index, raw in enumerate(([], None, "session-a", 12)):
            with self.subTest(raw=raw):
                name = f"nonobject-holder-{index}"
                session = self.covered_wait_phase(name)
                wait_id = self.run_command("start-wait", "--session-dir", str(session),
                                           "--kind", "WaitingForQuotaRefusal", at=1020)
                events = self.read_events(name)
                for event in events:
                    if event.get("wait_id") == wait_id:
                        event["holder"] = raw
                path = self.history_dir / "runs" / f"{name}.jsonl"
                _ = path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
                report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1030)))
                wait = next(wait for wait in cast(list[dict[str, object]], report["waits"]) if wait["wait_id"] == wait_id)
                observation, = cast(list[dict[str, object]], wait["holders"])
                self.assertEqual(observation["holder"], {"state": "MalformedHolder",
                    "reason": "holder must be an object", "raw_value": raw})

    def test_unparseable_holder_is_malformed_and_keeps_its_stored_fields(self) -> None:
        raw_records: tuple[dict[str, object], ...] = (
            {"state": "UnknownHolder", "session_id": "session-a"},
            {"state": "HolderNotNamed", "reason": ""},
            {"state": "NamedHolder", "resource_kind": "account", "resource": "account-a",
             "holder": {"state": "SessionHolder", "session_id": ""}},
        )
        for index, raw in enumerate(raw_records):
            with self.subTest(raw=raw):
                name = f"unparseable-holder-{index}"
                session = self.covered_wait_phase(name)
                wait_id = self.run_command("start-wait", "--session-dir", str(session),
                                           "--kind", "WaitingForQuotaRefusal", at=1020)
                events = self.read_events(name)
                for event in events:
                    if event.get("wait_id") == wait_id:
                        event["holder"] = raw
                path = self.history_dir / "runs" / f"{name}.jsonl"
                _ = path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
                report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1030)))
                wait, = cast(list[dict[str, object]], report["waits"])
                observation, = cast(list[dict[str, object]], wait["holders"])
                holder = cast(dict[str, object], observation["holder"])
                self.assertEqual(holder["state"], "MalformedHolder")
                self.assertEqual(holder["raw_value"], raw)
                self.assertTrue(holder["reason"])

    def test_unknown_holder_and_owner_fields_remain_visible_as_malformed(self) -> None:
        named: dict[str, object] = {"state": "NamedHolder", "resource_kind": "account", "resource": "account-a",
                                    "holder": {"state": "SessionHolder", "session_id": "session-a"}}
        raw_records: tuple[dict[str, object], ...] = (
            {**named, "unexpected": {"kept": [1, 2]}},
            {**named, "holder": {"state": "SessionHolder", "session_id": "session-a", "unexpected": 1}},
            {**named, "holder": {"state": "UnitHolder", "unit": "unit-a", "unexpected": 1}},
            {"state": "HolderNotNamed", "reason": "producer named no holder", "unexpected": 1},
        )
        for index, raw in enumerate(raw_records):
            with self.subTest(raw=raw):
                name = f"unknown-holder-fields-{index}"
                session = self.covered_wait_phase(name)
                wait_id = self.run_command("start-wait", "--session-dir", str(session),
                                           "--kind", "WaitingForQuotaRefusal", at=1020)
                events = self.read_events(name)
                for event in events:
                    if event.get("wait_id") == wait_id:
                        event["holder"] = raw
                path = self.history_dir / "runs" / f"{name}.jsonl"
                _ = path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
                _ = self.run_command("finish-wait", "--session-dir", str(session), "--wait-id", wait_id, at=1025)
                report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1030)))
                wait, = cast(list[dict[str, object]], report["waits"])
                observation, = cast(list[dict[str, object]], wait["holders"])
                holder = cast(dict[str, object], observation["holder"])
                self.assertEqual(holder["state"], "MalformedHolder")
                self.assertEqual(holder["raw_value"], raw)
                self.assertIn("unexpected", str(holder["reason"]))

    def test_each_wait_kind_records_its_cause_owner_phase_and_actual_end(self) -> None:
        session = self.covered_wait_phase("wait-kinds")
        kinds = ("WaitingForQuotaRefusal", "WaitingForMemoryOrSlot", "WaitingForMergeGate",
                 "WaitingForUser", "WaitingForSupplier", "ReadyWithoutCapacity")
        for index, kind in enumerate(kinds):
            started = 1020 + index * 10
            wait_id = self.run_command("start-wait", "--session-dir", str(session), "--kind", kind,
                                       "--reason", f"Cause {kind}", "--owner-session", "worker-session",
                                       "--unit", "unit-a", at=started)
            _ = self.run_command("finish-wait", "--session-dir", str(session), "--wait-id", wait_id, at=started + 5)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1100)))
        waits = cast(list[dict[str, object]], report["waits"])
        self.assertEqual((report["covered_n"], report["missing_n"]), (1, 0))
        self.assertEqual([wait["wait_kind"] for wait in waits], list(kinds))
        phase = next(event for event in self.read_events("wait-kinds") if event["event_type"] == "phase_started")
        for index, wait in enumerate(waits):
            self.assertEqual(wait["wait_reason"], f"Cause {kinds[index]}")
            self.assertEqual((wait["phase_id"], wait["phase_instance_id"], wait["owner_session"], wait["unit"]),
                             ("6", phase["phase_instance_id"], "worker-session", "unit-a"))
            end = cast(dict[str, object], wait["wait_end"])
            self.assertEqual(end, {"state": "Finished", "at": datetime.fromtimestamp(1025 + index * 10, UTC).isoformat(timespec="milliseconds"),
                                   "epoch": 1025 + index * 10})
            self.assertEqual(wait["wait_started_epoch"], 1020 + index * 10)

        for active_phase, finish in ((False, "finish-wait"), (True, "start-phase")):
            with self.subTest(active_phase=active_phase, finish=finish):
                name = "unit-wait-active" if active_phase else "unit-wait-no-phase"
                target_session = self.start_run(name, 1000)
                if active_phase:
                    self.start_phase_and_pass(target_session, 1005)
                before = self.read_events(name)
                for flags, missing in (
                        (("--reason", "the user approves the release"), "--by"),
                        (("--by", "the user"), "--reason")):
                    refused = self.run_failing_command("start-wait", "--session-dir", str(target_session),
                        "--kind", "WaitingForUser", "--target", "30", *flags, at=1015)
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertEqual(len(refused.stderr.strip().splitlines()), 1)
                    self.assertIn(missing, refused.stderr)
                    self.assertEqual(self.read_events(name), before)
                wait_id = self.run_command("start-wait", "--session-dir", str(target_session),
                    "--kind", "WaitingForUser", "--target", "30", "--by", "the user",
                    "--reason", "the user approves the release", "--owner-session", "director", at=1020)
                started = self.read_events(name)[-1]
                self.assertEqual((started["event_type"], started["wait_id"], started["wait_scope"],
                                  started["target_work"], started["wait_by"], started["wait_reason"]),
                                 ("wait_started", wait_id, "unit", "30", "the user", "the user approves the release"))
                self.assertEqual(started["wait_attribution"], {"state": "UnitTarget"})
                self.assertEqual((started["wait_kind"], started["wait_started_epoch"], started["owner_session"]),
                                 ("WaitingForUser", 1020, "director"))
                for field in ("phase_id", "phase_instance_id", "pass_instance_id"):
                    self.assertFalse(started.get(field), field)
                self.assertFalse(any(event["event_type"] == "wait_not_recorded" for event in self.read_events(name)))
                wait_ids = [wait_id]
                if finish == "start-phase":
                    wait_ids.append(self.run_command("start-wait", "--session-dir", str(target_session),
                        "--kind", "WaitingForUser", "--target", "30", "--by", "sdlc",
                        "--reason", "the user approves board-reasons", at=1025))
                    _ = self.run_command("start-phase", "--session-dir", str(target_session),
                        "--phase-id", "31", "--phase-title", "Other work", at=1030)
                    self.assertFalse(any(event["event_type"] == "wait_finished" and event.get("wait_id") == wait_id
                                         for event in self.read_events(name)))
                    _ = self.run_command("start-phase", "--session-dir", str(target_session),
                        "--phase-id", "30", "--phase-title", "Target work", at=1040)
                else:
                    _ = self.run_command("finish-wait", "--session-dir", str(target_session), "--wait-id", wait_id, at=1040)
                ended = [event for event in self.read_events(name) if event["event_type"] == "wait_finished"]
                self.assertCountEqual([event["wait_id"] for event in ended], wait_ids)
                for event in ended:
                    self.assertEqual(event["wait_end"],
                        {"state": "Finished", "at": "1970-01-01T00:17:20.000+00:00", "epoch": 1040})
                report = cast(dict[str, object], json.loads(self.run_command(
                    "waits", "--session-dir", str(target_session), at=1050)))
                self.assertEqual(report["missing_n"], 0)

    def test_explicit_and_account_probe_sessions_write_no_wait(self) -> None:
        session = self.covered_wait_phase("wait-probes")
        before = self.read_events("wait-probes")
        for flag in (True, False):
            with patch.dict(os.environ, {"CLAUDE_PROBE_SESSION": "0" if flag else "1"}):
                result = self.run_command("start-wait", "--session-dir", str(session), "--kind", "WaitingForQuotaRefusal",
                                          *(("--probe",) if flag else ()), at=1020)
            self.assertEqual(result, "")
        self.assertEqual(self.read_events("wait-probes"), before)

    def test_closing_one_overlapping_wait_leaves_the_other_open_and_phase_end_marks_it_unclosed(self) -> None:
        session = self.covered_wait_phase("wait-overlap")
        first = self.run_command("start-wait", "--session-dir", str(session), "--kind", "WaitingForUser", at=1020)
        second = self.run_command("start-wait", "--session-dir", str(session), "--kind", "WaitingForSupplier", at=1030)
        _ = self.run_command("finish-wait", "--session-dir", str(session), "--wait-id", first, at=1040)
        _ = self.run_command("finish-wait", "--session-dir", str(session), "--wait-id", first, at=1041)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1050)))
        waits = {str(wait["wait_id"]): wait for wait in cast(list[dict[str, object]], report["waits"])}
        self.assertEqual(waits[second]["wait_end"], {"state": "Open"})
        self.assertEqual(waits[first]["owner_session"], "main-wait-overlap")
        _ = self.run_command("finish-phase", "--session-dir", str(session), "--status", "completed", at=1060)
        _ = self.run_command("finish-wait", "--session-dir", str(session), "--wait-id", second, at=1070)
        events = self.read_events("wait-overlap")
        unclosed = [event for event in events if event["event_type"] == "wait_unclosed"]
        self.assertEqual(len(unclosed), 1)
        self.assertEqual((unclosed[0]["wait_id"], unclosed[0]["wait_started_epoch"], unclosed[0]["wait_end"]),
                         (second, 1030, {"state": "Unclosed"}))
        self.assertEqual(len([event for event in events if event["event_type"] == "wait_finished"]), 1)

    def test_waits_keep_parallel_and_reopened_phase_instances_apart(self) -> None:
        session = self.covered_wait_phase("wait-instances")
        first = self.run_command("start-wait", "--session-dir", str(session), "--kind", "WaitingForUser", at=1020)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "7", "--phase-title", "Other", at=1030)
        second = self.run_command("start-wait", "--session-dir", str(session), "--phase-id", "7",
                                  "--kind", "WaitingForSupplier", at=1040)
        third = self.run_command("start-wait", "--session-dir", str(session), "--phase-id", "6", "--kind", "WaitingForMergeGate", at=1045)
        _ = self.run_command("finish-phase", "--session-dir", str(session), "--phase-id", "6", "--status", "completed", at=1050)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "6", "--phase-title", "Reopened", at=1060)
        reopened = self.run_command("start-wait", "--session-dir", str(session), "--phase-id", "6",
                                    "--kind", "WaitingForUser", at=1070)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1080)))
        waits = {str(wait["wait_id"]): wait for wait in cast(list[dict[str, object]], report["waits"])}
        self.assertEqual(waits[first]["wait_end"], {"state": "Unclosed"})
        self.assertEqual(waits[third]["phase_instance_id"], waits[first]["phase_instance_id"])
        self.assertEqual(waits[second]["wait_end"], {"state": "Open"})
        self.assertNotEqual(waits[reopened]["phase_instance_id"], waits[first]["phase_instance_id"])
        self.assertEqual(waits[reopened]["wait_end"], {"state": "Open"})

    def test_covered_phase_without_any_wait_reports_zero_instead_of_missing_history(self) -> None:
        session = self.covered_wait_phase("wait-zero")
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1020)))
        self.assertEqual((report["covered_n"], report["missing_n"], report["waits"]), (1, 0, []))
        phase = cast(list[dict[str, object]], report["phases"])[0]
        self.assertEqual((phase["state"], phase["wait_n"]), ("Covered", 0))

    def test_waits_follow_the_live_pass_across_reused_servers_and_parallel_phases(self) -> None:
        session = self.covered_wait_phase("wait-slot")
        self.team_slot = "impl"
        _ = self.run_command("start-pass", "--session-dir", str(session), "--phase-id", "6",
                             "--pass-kind", "impl", "--activity", "work in six", "--called-task", "direct.impl",
                             "--called-family", "codex", "--called-model", "gpt-called", at=1015)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "7",
                             "--phase-title", "Parallel phase", at=1020)
        self.team_slot = "test"
        _ = self.run_command("start-pass", "--session-dir", str(session), "--phase-id", "7",
                             "--pass-kind", "impl", "--activity", "work in seven", "--called-task", "direct.impl",
                             "--called-family", "codex", "--called-model", "gpt-called", at=1025)
        with patch.dict(os.environ, {"UNIT_PHASE_ID": "closed-server-phase"}):
            first = self.run_command("start-wait", "--session-dir", str(session), "--slot", "impl",
                                     "--kind", "WaitingForMemoryOrSlot", at=1030)
            self.team_slot = "impl"
            _ = self.run_command("finish-pass", "--session-dir", str(session), "--status", "completed", at=1040)
            _ = self.run_command("start-pass", "--session-dir", str(session), "--phase-id", "7",
                                 "--pass-kind", "impl", "--activity", "next dispatch", "--called-task", "direct.impl",
                                 "--called-family", "codex", "--called-model", "gpt-called", at=1045)
            second = self.run_command("start-wait", "--session-dir", str(session), "--slot", "impl",
                                      "--kind", "WaitingForMemoryOrSlot", at=1050)
        records = {str(event["wait_id"]): event for event in self.read_events("wait-slot")
                   if event["event_type"] == "wait_started"}
        self.assertEqual((records[first]["phase_id"], records[second]["phase_id"]), ("6", "7"))
        self.assertNotEqual(records[first]["phase_instance_id"], records[second]["phase_instance_id"])

    def test_wait_without_an_open_pass_is_counted_without_borrowing_the_current_phase(self) -> None:
        session = self.covered_wait_phase("wait-missing-slot")
        printed_id = self.run_command("start-wait", "--session-dir", str(session), "--slot", "absent",
                                      "--kind", "WaitingForMemoryOrSlot", "--reason", "admission busy", at=1020)
        self.assertEqual(printed_id, "")
        wait_id = str(next(event for event in self.read_events("wait-missing-slot")
                           if event["event_type"] == "wait_not_recorded")["wait_id"])
        _ = self.run_command("finish-wait", "--session-dir", str(session), "--wait-id", wait_id, at=1030)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1040)))
        self.assertEqual((report["missing_n"], report["waits"]), (1, []))
        missing = cast(list[dict[str, object]], report["missing"])[0]
        self.assertEqual((missing["wait_id"], missing["requested_slot"], missing["phase_instance_id"]),
                         (wait_id, "absent", ""))
        self.assertIn("no open pass", str(missing["wait_record_state"]))
        self.assertEqual(missing["wait_end"], {"state": "NotRecorded"})
        self.assertEqual(missing["wait_reason"], "admission busy")

    def test_merge_wait_can_start_after_finish_and_keeps_the_original_phase_instance(self) -> None:
        session = self.covered_wait_phase("wait-after-phase")
        original = next(event for event in self.read_events("wait-after-phase") if event["event_type"] == "phase_started")
        _ = self.run_command("finish-phase", "--session-dir", str(session), "--status", "completed", at=1020)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "6",
                             "--phase-title", "Reopened six", at=1030)
        wait_id = self.run_command("start-wait", "--session-dir", str(session), "--phase-instance-id",
                                   str(original["phase_instance_id"]), "--kind", "WaitingForMergeGate", at=1040)
        _ = self.run_command("finish-wait", "--session-dir", str(session), "--wait-id", wait_id, at=1050)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1060)))
        wait = cast(list[dict[str, object]], report["waits"])[0]
        self.assertEqual(wait["phase_instance_id"], original["phase_instance_id"])
        self.assertEqual(wait["phase_id"], "6")
        self.assertEqual(cast(dict[str, object], wait["wait_end"])["epoch"], 1050)
        phases = cast(list[dict[str, object]], report["phases"])
        self.assertEqual([(phase["wait_n"], phase["state"]) for phase in phases], [(1, "Covered"), (0, "Covered")])

    def test_missing_merge_emission_prevents_covered_zero_and_obeys_the_read_window(self) -> None:
        session = self.covered_wait_phase("wait-missing-merge")
        original = next(event for event in self.read_events("wait-missing-merge") if event["event_type"] == "phase_started")
        _ = self.run_command("finish-phase", "--session-dir", str(session), "--status", "completed", at=1020)
        _ = self.run_command("start-wait", "--session-dir", str(session), "--phase-instance-id",
                             str(original["phase_instance_id"]), "--kind", "WaitingForMergeGate",
                             "--missing-reason", "gate observer lost its start", at=1030)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1040)))
        phase = cast(list[dict[str, object]], report["phases"])[0]
        self.assertEqual((report["covered_n"], report["missing_n"], phase["state"]), (0, 1, "HistoryNotRecorded"))
        self.assertNotIn("wait_n", phase)
        self.assertEqual(phase["wait_missing_n"], 1)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session),
                                  "--since", "1970-01-01T00:17:10Z", "--until", "1970-01-01T00:17:20Z", at=1050)))
        self.assertEqual((report["phases"], report["missing_n"]), ([], 1))
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session),
                                  "--until", "1970-01-01T00:17:10Z", at=1050)))
        self.assertEqual(report["missing_n"], 0)

    def test_unknown_phase_instance_is_a_missing_record_even_when_another_phase_is_open(self) -> None:
        session = self.covered_wait_phase("wait-unknown-instance")
        _ = self.run_command("start-wait", "--session-dir", str(session), "--phase-instance-id", "unknown-instance",
                             "--kind", "WaitingForMergeGate", at=1020)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1040)))
        missing = cast(list[dict[str, object]], report["missing"])[0]
        self.assertEqual((report["missing_n"], missing["requested_phase_instance_id"], missing["phase_instance_id"]),
                         (1, "unknown-instance", ""))

    def test_emitter_without_a_phase_selector_records_the_miss_without_charging_an_open_phase(self) -> None:
        session = self.covered_wait_phase("wait-no-selector")
        _ = self.run_command("start-wait", "--session-dir", str(session), "--kind", "WaitingForMemoryOrSlot",
                             "--missing-reason", "verification has no worker slot", at=1020)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1040)))
        missing = cast(list[dict[str, object]], report["missing"])[0]
        self.assertEqual((report["missing_n"], missing["phase_id"], missing["phase_instance_id"]), (1, "", ""))
        phase = cast(list[dict[str, object]], report["phases"])[0]
        self.assertEqual((phase["state"], phase["wait_n"]), ("Covered", 0))

    def test_covered_zero_and_old_unrecorded_phase_are_distinct_and_window_is_half_open(self) -> None:
        session = self.covered_wait_phase("wait-window")
        _ = self.run_command("start-wait", "--session-dir", str(session), "--kind", "WaitingForUser", at=1020)
        _ = self.run_command("start-wait", "--session-dir", str(session), "--kind", "WaitingForSupplier", at=1030)
        history_file = self.history_dir / "runs" / "wait-window.jsonl"
        events = self.read_events("wait-window")
        old_phase = dict(next(event for event in events if event["event_type"] == "phase_started"))
        old_phase.update({"run_id": "old", "phase_instance_id": "old-phase", "timestamp_epoch": 1015})
        del old_phase["wait_coverage"]
        _ = history_file.write_text("\n".join(json.dumps(event) for event in [*events, old_phase]))
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--since", "1970-01-01T00:16:50Z",
                                            "--until", "1970-01-01T00:17:00Z", at=1100)))
        self.assertEqual((report["covered_n"], report["missing_n"]), (1, 1))
        phases = cast(list[dict[str, object]], report["phases"])
        self.assertEqual(phases[0]["wait_n"], 0)
        self.assertEqual(phases[1]["state"], "HistoryNotRecorded")
        self.assertNotIn("wait_n", phases[1])
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--since", "1970-01-01T00:17:00Z",
                                            "--until", "1970-01-01T00:17:10Z", at=1100)))
        self.assertEqual([wait["wait_kind"] for wait in cast(list[dict[str, object]], report["waits"])], ["WaitingForUser"])

    def test_wait_rows_without_ids_count_as_ignored_and_unrecorded_for_their_phase(self) -> None:
        name = "wait-without-id"
        session = self.covered_wait_phase(name)
        _ = self.run_command("start-wait", "--session-dir", str(session), "--kind", "WaitingForUser", at=1020)
        events = self.read_events(name)
        wait = next(event for event in events if event["event_type"] == "wait_started")
        history = self.history_dir / "runs" / f"{name}.jsonl"
        for event_type in ("wait_started", "wait_finished", "wait_unclosed", "wait_not_recorded"):
            for absent in (True, False):
                with self.subTest(event_type=event_type, absent=absent):
                    broken = {**wait, "event_type": event_type, "wait_id": ""}
                    if absent:
                        del broken["wait_id"]
                    _ = history.write_text("\n".join(json.dumps(event) for event in [*events[:-1], broken]))
                    for arguments in ((), ("--session-dir", str(session))):
                        report = cast(dict[str, object], json.loads(self.run_command("waits", *arguments, at=1040)))
                        phase, = cast(list[dict[str, object]], report["phases"])
                        self.assertEqual((report["ignored_n"], report["wait_without_id_n"], report["covered_n"]), (1, 1, 0))
                        self.assertEqual((phase["state"], phase["reason"], phase["wait_without_id_n"]),
                                         ("HistoryNotRecorded", "wait record has no wait id", 1))
                        self.assertNotIn("wait_n", phase)
                        self.assertEqual(report["waits"], [])

    def test_wait_without_id_keeps_missing_record_fields_and_matches_both_phase_keys(self) -> None:
        name = "wait-without-id-and-missing"
        session = self.covered_wait_phase(name)
        phase = next(event for event in self.read_events(name) if event["event_type"] == "phase_started")
        _ = self.run_command("start-wait", "--session-dir", str(session), "--phase-instance-id",
                             str(phase["phase_instance_id"]), "--kind", "WaitingForMergeGate",
                             "--missing-reason", "observer missed start", at=1020)
        events = self.read_events(name)
        broken = {**events[-1], "wait_id": "", "event_type": "wait_finished"}
        other_run = {**phase, "run_id": "other-run"}
        other_phase = {**phase, "phase_instance_id": "other-phase"}
        _ = (self.history_dir / "runs" / f"{name}.jsonl").write_text(
            "\n".join(json.dumps(event) for event in [*events, broken, other_run, other_phase]))
        report = cast(dict[str, object], json.loads(self.run_command("waits", at=1040)))
        first, second, third = cast(list[dict[str, object]], report["phases"])
        self.assertEqual((report["wait_without_id_n"], report["ignored_n"], report["missing_record_n"]), (1, 1, 1))
        self.assertEqual((first["state"], first["reason"], first["wait_missing_n"], first["recorded_wait_n"],
                          first["wait_without_id_n"]), ("HistoryNotRecorded", "wait emission has a missing record", 1, 0, 1))
        self.assertEqual((second["state"], third["state"]), ("Covered", "Covered"))
        self.assertNotIn("wait_without_id_n", second)
        self.assertNotIn("wait_without_id_n", third)

    def phase_source_fixture(self, name: str, *, production: str = "Hana",
                             unit: str = "widgets", recorded: bool = True) -> tuple[Path, Path, Path]:
        session = self.start_run(name, 1000)
        worktree = self.root / "widget-enhancements"
        worktree.mkdir()
        git_directory = self.root / "hana" / ".git" / "worktrees" / "widget-enhancements"
        git_directory.mkdir(parents=True)
        _ = (git_directory / "commondir").write_text("../..\n")
        _ = (worktree / ".git").write_text("gitdir: ../hana/.git/worktrees/widget-enhancements\n")
        plan = worktree / "tool-based-ui-widget.md"
        _ = plan.write_text("# Widgets\n")
        document = self.root / "hana-production.md"
        _ = document.write_text("# Production\n")
        member: staff.StaffRow | None = None
        if recorded:
            owner = recorded_showrunner(production, document)
            member = fixture_member("unit", name=unit, parent=owner.id,
                                    worktree=staff.PresentWorktree(remote.local_machine(), worktree))
        _ = (worktree / ".unit.toml").write_text(f'plan = "{plan.name}"\nresponsibilities = []\n')
        state_path = session / "progress_history_state.json"
        state = cast(dict[str, object], json.loads(state_path.read_text()))
        state.update(working_dir=str(worktree), worktree=worktree.name,
                     project_plan_doc=plan.name, plan_doc="superseded-plan.md")
        if member is not None:
            state[unit_runs.OWNER_FIELD] = member.id
        _ = state_path.write_text(json.dumps(state))
        return session, worktree, plan

    def test_new_phase_records_plan_production_and_common_repository_before_worktree_is_retired(self) -> None:
        name = "phase-source-new"
        session, worktree, plan = self.phase_source_fixture(name)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "6",
                             "--phase-title", "Phase source", at=1010)
        started = next(event for event in self.read_events(name) if event["event_type"] == "phase_started")
        self.assertEqual(started["production"], {"state": "Recorded", "value": "Hana"})
        self.assertEqual(started["unit"], {"state": "Recorded", "value": "widgets"})
        self.assertEqual(started["repository"], {"state": "Recorded", "value": "hana"})
        _ = worktree.rename(self.root / "retired-worktree")
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1040)))
        phase, = cast(list[dict[str, object]], report["phases"])
        self.assertEqual(phase["plan_doc"], {"state": "Recorded", "value": plan.name})
        self.assertEqual(phase["production"], started["production"])
        self.assertEqual(phase["repository"], started["repository"])
        self.assertEqual(phase["unit"], "widget-enhancements")

    def test_phase_source_prefers_explicit_run_identity_to_staff(self) -> None:
        name = "phase-source-explicit"
        session, worktree, plan = self.phase_source_fixture(name, recorded=False)
        owner = fixture_member("showrunner", name="Other production")
        _ = fixture_member("unit", name="other", parent=owner.id,
                           worktree=staff.PresentWorktree(remote.local_machine(), worktree))
        _ = self.run_command("set-unit", "--session-dir", str(session), "--production", "Other production",
                             "--unit", "other", at=1005)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "6",
                             "--phase-title", "Phase source", at=1010)
        started = next(event for event in self.read_events(name) if event["event_type"] == "phase_started")
        self.assertEqual((started["production"], started["unit"]),
                         ({"state": "Recorded", "value": "Other production"}, {"state": "Recorded", "value": "other"}))
        self.assertEqual(started["working_dir"], str(worktree))
        current = pass_recorder.staff_directory(dict(started), staff.snapshot())
        self.assertEqual(current["working_dir"], str(worktree))
        report = cast(dict[str, object], json.loads(self.run_command("waits", at=1040)))
        phase, = cast(list[dict[str, object]], report["phases"])
        self.assertEqual(phase["production"], started["production"])
        self.assertEqual(phase["plan_doc"], {"state": "Recorded", "value": plan.name})

    def test_old_phases_resolve_staff_and_common_repository_once_per_run(self) -> None:
        name = "phase-source-old"
        session, worktree, plan = self.phase_source_fixture(name)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "6",
                             "--phase-title", "Phase source", at=1010)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "7",
                             "--phase-title", "Next phase source", at=1020)
        events = self.read_events(name)
        for event in events:
            if event["event_type"] == "phase_started":
                for key in ("production", "unit", "repository", "wait_coverage"):
                    del event[key]
                # Legacy plan_doc is still used when project_plan_doc is empty.
                event.update(project_plan_doc="", plan_doc=plan.name)
        _ = (self.history_dir / "runs" / f"{name}.jsonl").write_text("\n".join(json.dumps(event) for event in events))
        reads: list[Path] = []
        read_text = Path.read_text

        def read_source(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
            reads.append(path)
            return read_text(path, encoding=encoding, errors=errors)

        with (
            patch.object(Path, "read_text", read_source),
            patch.object(git_files, "_read_entry", wraps=git_files._read_entry) as read_git,  # pyright: ignore[reportPrivateUsage]
            patch.object(subprocess, "run", side_effect=AssertionError("waits must only read files")),
        ):
            report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1040)))
        reads.extend(cast(Path, call.args[0]) for call in read_git.call_args_list)
        phases = cast(list[dict[str, object]], report["phases"])
        self.assertEqual(len(phases), 2)
        for phase in phases:
            self.assertEqual(phase["state"], "HistoryNotRecorded")
            self.assertEqual(phase["plan_doc"], {"state": "Recorded", "value": plan.name})
            self.assertEqual(phase["production"], {"state": "Recorded", "value": "Hana"})
            self.assertEqual(phase["repository"], {"state": "Recorded", "value": "hana"})
        self.assertEqual(reads.count(plan), 0)
        self.assertEqual(reads.count(worktree / ".git"), 1)
        self.assertEqual(sum(path.name == "commondir" for path in reads), 1)

    def test_old_phase_with_removed_worktree_reports_metadata_not_recorded(self) -> None:
        name = "phase-source-gone"
        session, worktree, plan = self.phase_source_fixture(name, recorded=False)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "6",
                             "--phase-title", "Phase source", at=1010)
        events = self.read_events(name)
        for event in events:
            if event["event_type"] == "phase_started":
                for key in ("production", "unit", "repository", "wait_coverage"):
                    del event[key]
        history = self.history_dir / "runs" / f"{name}.jsonl"
        _ = history.write_text("\n".join(json.dumps(event) for event in events))
        _ = worktree.rename(self.root / "retired-worktree")
        report = cast(dict[str, object], json.loads(self.run_command("waits", at=1040)))
        phase, = cast(list[dict[str, object]], report["phases"])
        self.assertEqual(phase["plan_doc"], {"state": "Recorded", "value": plan.name})
        self.assertEqual(phase["state"], "HistoryNotRecorded")
        for field in ("production", "repository"):
            value = cast(dict[str, object], phase[field])
            self.assertEqual(value["state"], "NotRecorded")
            self.assertTrue(value["reason"])
        for event in events:
            event.update(project_plan_doc="", plan_doc="")
        _ = history.write_text("\n".join(json.dumps(event) for event in events))
        report = cast(dict[str, object], json.loads(self.run_command("waits", at=1040)))
        phase, = cast(list[dict[str, object]], report["phases"])
        self.assertEqual(phase["plan_doc"], {"state": "NotRecorded", "reason": "phase has no plan document"})




    def test_plain_production_names_do_not_require_a_production_doc(self) -> None:
        name = "phase-production-plain-name"
        session, worktree, plan = self.phase_source_fixture(name, production="tool-based-ui",
                                                               unit="geometry-material")
        _ = plan.write_text("# Geometry material\n",
                            encoding="utf-8")
        self.assertFalse((worktree / "tool-based-ui").exists())
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "6",
                             "--phase-title", "Plain production name", at=1010)
        report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1040)))
        phase, = cast(list[dict[str, object]], report["phases"])
        self.assertEqual(phase["production"], {"state": "Recorded", "value": "tool-based-ui"})

    def test_new_phases_record_production_without_requiring_a_unit_header(self) -> None:
        name = "phase-bare-production-new"
        session, _worktree, plan = self.phase_source_fixture(name)
        plans = ("# Plan", "# Updated plan")
        for index, text in enumerate(plans):
            with self.subTest(plan=text):
                _ = plan.write_text(text + "\n", encoding="utf-8")
                _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", str(index + 1),
                                     "--phase-title", "Production without unit", at=1010 + index)
                started = [event for event in self.read_events(name) if event["event_type"] == "phase_started"][-1]
                self.assertEqual(started["production"], {"state": "Recorded", "value": "Hana"})
                self.assertEqual(started["unit"], {"state": "Recorded", "value": "widgets"})
                report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1040)))
                phase = cast(list[dict[str, object]], report["phases"])[-1]
                self.assertEqual(phase["production"], {"state": "Recorded", "value": "Hana"})

    def test_old_phases_read_production_from_staff_without_a_plan_header(self) -> None:
        name = "phase-bare-production-old"
        session, _worktree, plan = self.phase_source_fixture(name)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "6",
                             "--phase-title", "Legacy production", at=1010)
        events = self.read_events(name)
        for event in events:
            if event["event_type"] == "phase_started":
                for key in ("production", "unit", "repository", "wait_coverage"):
                    del event[key]
        _ = (self.history_dir / "runs" / f"{name}.jsonl").write_text("\n".join(json.dumps(event) for event in events))
        for text in ("# Plan", "# Updated plan"):
            with self.subTest(plan=text):
                _ = plan.write_text(text + "\n", encoding="utf-8")
                report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1040)))
                phase, = cast(list[dict[str, object]], report["phases"])
                self.assertEqual(phase["production"], {"state": "Recorded", "value": "Hana"})
                self.assertEqual(phase["state"], "HistoryNotRecorded")

    def test_phase_start_reads_names_from_the_staff_row_and_ignores_run_state_names(self) -> None:
        name = "phase-partial-source"
        session, _worktree, plan = self.phase_source_fixture(name, production="natedev", unit="herdr")
        state_path = session / "progress_history_state.json"
        for index, (field, value) in enumerate((
            ("unit", "assigned"),
            ("production", "assigned-production"),
        )):
            with self.subTest(field=field):
                state = cast(dict[str, object], json.loads(state_path.read_text()))
                _ = state.pop("production", None)
                _ = state.pop("unit", None)
                state[field] = value
                _ = state_path.write_text(json.dumps(state))
                _ = plan.write_text("# Plan\n", encoding="utf-8")
                _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", str(index + 1),
                                     "--phase-title", "Independent source fields", at=1010 + index)
                started = [event for event in self.read_events(name) if event["event_type"] == "phase_started"][-1]
                self.assertEqual(started["production"], {"state": "Recorded", "value": "natedev"})
                self.assertEqual(started["unit"], {"state": "Recorded", "value": "herdr"})
                report = cast(dict[str, object], json.loads(self.run_command("waits", at=1040)))
                self.assertEqual(cast(list[dict[str, object]], report["phases"])[-1]["production"], started["production"])

    def test_waits_returns_json_when_a_legacy_plan_is_invalid_utf8_or_unreadable(self) -> None:
        name = "phase-unreadable-plan"
        session, worktree, plan = self.phase_source_fixture(name, recorded=False)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "6",
                             "--phase-title", "Unreadable legacy plan", at=1010)
        events = self.read_events(name)
        for event in events:
            if event["event_type"] == "phase_started":
                for key in ("production", "unit", "repository", "wait_coverage"):
                    del event[key]
        _ = (self.history_dir / "runs" / f"{name}.jsonl").write_text("\n".join(json.dumps(event) for event in events))
        _ = plan.write_bytes(b"# Plan\n\xff")
        for unavailable in ("invalid UTF-8", "missing file", "directory"):
            with self.subTest(unavailable=unavailable):
                if unavailable == "missing file":
                    plan.unlink()
                elif unavailable == "directory":
                    plan.mkdir()
                report = cast(dict[str, object], json.loads(self.run_command("waits", "--session-dir", str(session), at=1040)))
                phase, = cast(list[dict[str, object]], report["phases"])
                production = cast(dict[str, object], phase["production"])
                self.assertEqual(production["state"], "NotRecorded")
                self.assertIn("phase plan cannot be read:", str(production["reason"]))
                self.assertEqual(phase["repository"], {"state": "Recorded", "value": "hana"})
                self.assertEqual(phase["unit"], worktree.name)
                self.assertEqual(phase["state"], "HistoryNotRecorded")

    def test_wait_reader_does_not_create_a_missing_session_or_its_lock(self) -> None:
        missing = self.root / "absent-reader"
        result = self.run_failing_command("waits", "--session-dir", str(missing), at=1100)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(missing.exists())

    def test_wait_events_and_coverage_do_not_change_old_history_readers(self) -> None:
        session = self.start_run("wait-old-readers", 1000)
        self.start_phase_and_pass(session, 1010)
        wait_id = self.run_command("start-wait", "--session-dir", str(session), "--kind", "WaitingForMemoryOrSlot", at=1020)
        _ = self.run_command("finish-wait", "--session-dir", str(session), "--wait-id", wait_id, at=1030)
        _ = self.run_command("finish-phase", "--session-dir", str(session), "--status", "completed", at=1060)
        events = self.read_events("wait-old-readers")
        old = [{key: value for key, value in event.items() if key != "wait_coverage"} for event in events
               if not str(event["event_type"]).startswith("wait_")]
        self.assertEqual(load_phases(events), load_phases(old))
        normalize = cast(Callable[[str, dict[str, object], dict[str, int], dict[str, int]], object],
                         vars(stage_history)["_normalize"])
        rows = [normalize("unit-history", event, {}, {}) for event in events]
        old_rows = [normalize("unit-history", event, {}, {}) for event in old]
        self.assertEqual([row for row in rows if row is not None], [row for row in old_rows if row is not None])
        self.assertEqual(len([row for row in rows if row is not None]), 1)

    def test_merge_receipts_distinguish_source_and_merge_and_deduplicate_retries(self) -> None:
        with patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.history_dir)}):
            first = progress_history.write_merge_receipt(project="hana", phase_id="6", merge_commit="merge-a",
                       source_checkpoint="source-a", target_branch="sdlc", merged_at=1020)
            retry = progress_history.write_merge_receipt(project="hana", phase_id="6", merge_commit="merge-a",
                       source_checkpoint="source-a", target_branch="sdlc", merged_at=1080)
            _ = progress_history.write_merge_receipt(project="hana", phase_id="child", merge_commit="merge-b",
                       source_checkpoint="source-b", target_branch="sdlc", merged_at=1030, issue="HI7")
        self.assertEqual(retry, first)
        report = cast(dict[str, object], json.loads(self.run_command("receipts", "--since", "1970-01-01T00:17:00Z",
                                    "--until", "1970-01-01T00:17:10Z", "--project", "hana", at=1100)))
        self.assertEqual((report["covered_n"], report["missing_n"]), (1, 0))
        receipt = cast(list[dict[str, object]], report["receipts"])[0]
        self.assertEqual((receipt["merge_commit"], receipt["source_checkpoint"], receipt["target_branch"], receipt["phase_id"]),
                         ("merge-a", "source-a", "sdlc", "6"))
        self.assertEqual(receipt["merged_at"], "1970-01-01T00:17:00.000+00:00")
        missing = cast(dict[str, object], json.loads(self.run_command("receipts", "--merge-commit", "without-receipt", at=1100)))
        self.assertEqual((missing["covered_n"], missing["missing_n"], missing["missing"]),
                         (0, 1, [{"state": "ReceiptMissing", "merge_commit": "without-receipt"}]))
        self.assertEqual(len((self.history_dir / "merge_receipts.jsonl").read_text().splitlines()), 2)

    def test_receipt_reader_reports_missing_history_without_creating_it(self) -> None:
        report = cast(dict[str, object], json.loads(self.run_command("receipts", "--merge-commit", "missing", at=1100)))
        self.assertEqual((report["covered_n"], report["missing_n"]), (0, 1))
        self.assertFalse(self.history_dir.exists())

    def test_start_phase_records_work_order_size(self) -> None:
        started_at = 60_000
        session_dir = self.start_run("sized", started_at)
        work_order = self.root / "work_order.md"
        work_order_lines = [
            "**Goal:** wire the retry path",
            "",
            "- touch `src/retry.rs`",
            "- touch `src/lib.rs`",
            "- keep `RetryBudget` intact",
        ]
        _ = work_order.write_text(
            "\n".join(work_order_lines) + "\n",
            encoding="utf-8",
        )
        _ = self.run_command(
            "start-phase",
            "--session-dir",
            str(session_dir),
            "--phase-id",
            "3",
            "--phase-title",
            "Retry handling",
            "--work-order-file",
            str(work_order),
            at=started_at,
        )
        history_text = (self.history_dir / "runs" / "sized.jsonl").read_text(encoding="utf-8")
        self.assertIn('"work_order_lines":4', history_text)
        self.assertIn('"work_order_top_level_bullets":3', history_text)
        self.assertIn('"work_order_file_targets":2', history_text)

    def run_unowned_command(
        self, *arguments: str, at: int, former: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Invoke the recorder the way a caller outside a launcher would, with `former` names added."""
        environment = os.environ.copy()
        environment["UNIT_HISTORY_DIR"] = str(self.history_dir)
        environment["CONF_DIR"] = str(Path(self.config_file).parent)
        environment["TZ"] = "UTC"
        environment["USER_ZONE"] = "UTC"
        environment["UNIT_NOW_EPOCH"] = str(at)
        _ = environment.pop("UNIT_PASS_OWNER", None)
        if self.team_slot:
            environment["UNIT_TEAM_ROLE"] = self.team_slot
        else:
            _ = environment.pop("UNIT_TEAM_ROLE", None)
        self.isolate_recorder_roots(environment)
        self.isolate_identity(environment)
        environment.update(former or {})
        return invoke_recorder(self.valid_launch_arguments(arguments), environment, Path.cwd())

    def test_starting_a_phase_reactivates_a_finished_run_without_replacing_its_workers(self) -> None:
        for status, failure in (("completed", "none"), ("error", "none"),
                                ("completed", "stale-pointer"), ("completed", "claim"),
                                ("completed", "state-write")):
            with self.subTest(status=status, failure=failure):
                name = f"reactivate-{status}-{failure}"
                session_dir = self.start_run(name, 20_000, staff_owned=True)
                roster = session_dir / "mesh_roster.json"
                original = json.dumps({"unrelated-address": {
                    "thread_id": "kept-thread", "role": "impl", "status": "paused",
                    "model": "gpt-fixture-sol",
                }})
                _ = roster.write_text(original, encoding="utf-8")
                _ = self.run_command("finish-run", "--session-dir", str(session_dir),
                                     "--status", status, at=20_020)
                owner = unit_runs.run_owner(self.read_state(session_dir), staff.initial_snapshot())
                assert isinstance(owner, staff.StaffRow)
                if failure == "stale-pointer":
                    _ = staff.set_run(owner.id, staff.OpenRun(session_dir))
                    before = self.read_state(session_dir)
                    refused = self.run_failing_command(
                        "start-phase", "--session-dir", str(session_dir),
                        "--phase-id", "4", "--phase-title", "Resume the unit", at=20_025)
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertIn("complete the pending run end before reopening it", refused.stderr)
                    self.assertEqual(self.read_state(session_dir), before)
                    _ = self.run_command("finish-run", "--session-dir", str(session_dir),
                                         "--status", status, at=20_026)
                if failure == "state-write":
                    with patch.object(progress_history, "_write_state", side_effect=OSError("state write failed")):
                        with self.assertRaisesRegex(OSError, "state write failed"):
                            _ = self.run_command(
                                "start-phase", "--session-dir", str(session_dir),
                                "--phase-id", "4", "--phase-title", "Resume the unit", at=20_025,
                            )
                    self.assertIsNone(unit_runs.open_run(owner.current_session))
                    self.assertEqual(self.read_state(session_dir)["status"], status)
                if failure == "claim":
                    lock = self.root / "staff.json.lock"
                    lock.unlink()
                    lock.mkdir()
                    try:
                        with self.assertRaises(staff.StaffUnreadable):
                            _ = self.run_command(
                                "start-phase", "--session-dir", str(session_dir),
                                "--phase-id", "4", "--phase-title", "Resume the unit", at=20_025,
                            )
                    finally:
                        lock.rmdir()
                    self.assertIsNone(unit_runs.open_run(owner.current_session))
                    self.assertNotIn("status", self.read_state(session_dir))
                    self.assertNotIn("finished_at", self.read_state(session_dir))
                _ = self.run_command(
                    "start-phase", "--session-dir", str(session_dir),
                    "--phase-id", "4", "--phase-title", "Resume the unit", at=20_030,
                    claude_session=f"main-{name}",
                )
                state = self.read_state(session_dir)
                self.assertNotIn("status", state)
                self.assertNotIn("finished_at", state)
                self.assertEqual(unit_runs.open_run(fixture_runtime_id(f"main-{name}")), session_dir)
                self.assertEqual(roster.read_text(encoding="utf-8"), original)
                events = self.read_events(name)
                self.assertEqual(len([event for event in events
                                     if event.get("event_type") == "reopened"]),
                                 2 if failure in ("claim", "state-write") else 1)
                self.assertEqual(events[-1]["event_type"], "phase_started")
                _ = self.run_command("finish-run", "--session-dir", str(session_dir),
                                     "--status", "stopped", at=20_050)
                self.assertEqual(self.read_state(session_dir)["status"], "stopped")
                self.assertEqual(len([event for event in self.read_events(name)
                                     if event.get("event_type") == "run_finished"]), 2)

    def test_starting_the_same_phase_twice_records_only_one_run_reactivation(self) -> None:
        session_dir = self.start_run("reactivate-once", 20_000, staff_owned=True)
        _ = self.run_command("finish-run", "--session-dir", str(session_dir),
                             "--status", "completed", at=20_020)
        arguments = ("start-phase", "--session-dir", str(session_dir),
                     "--phase-id", "4", "--phase-title", "Resume once")
        _ = self.run_command(*arguments, at=20_030, claude_session="main-reactivate-once")
        _ = self.run_command(*arguments, at=20_040, claude_session="main-reactivate-once")
        events = self.read_events("reactivate-once")
        self.assertEqual([event["event_type"] for event in events].count("reopened"), 1)
        self.assertEqual([event["event_type"] for event in events].count("phase_started"), 1)

    def test_a_completed_phase_clears_its_enrolled_state_and_a_reopen_restores_it(self) -> None:
        session_dir = self.start_run("reopen", 20_000)
        start = ("start-phase", "--session-dir", str(session_dir), "--phase-id", "3", "--phase-title", "Retry handling")
        _ = self.run_command(*start, at=20_010)
        phase_dir = phase_reservation.phase_directory(session_dir, "3")
        _ = phase_reservation.enroll(phase_dir, "3", "board_ready")
        _ = self.run_command("finish-phase", "--session-dir", str(session_dir), "--status", "completed", at=20_020)
        self.assertFalse((phase_dir / phase_reservation.STATE_FILE).exists())
        _ = self.run_command(*start, at=20_030)
        self.assertEqual(phase_reservation.read_state(phase_dir), {"kind": "enrolled_awaiting_first_touch", "phase": "3"})

    def test_a_launcher_started_before_the_rename_owns_its_pass_by_the_former_names(self) -> None:
        session_dir = self.start_run("former", 20_000)
        _ = self.run_command("start-phase", "--session-dir", str(session_dir), "--phase-id", "3",
                             "--phase-title", "Retry handling", at=20_010)
        started = self.run_unowned_command(
            "start-pass", "--session-dir", str(session_dir), "--pass-kind", "review",
            "--activity", "reviewing", "--called-task", "direct.review", "--called-family", "codex",
            "--called-model", "gpt-called", at=20_020,
            former={"PLAN_DELEGATE_PASS_OWNER": "launcher", "PLAN_DELEGATE_TEAM_ROLE": "former-slot"})
        self.assertEqual(started.returncode, 0, started.stderr)
        history = (self.history_dir / "runs" / "former.jsonl").read_text(encoding="utf-8")
        self.assertIn('"team_slot":"former-slot"', history)

    def test_start_pass_outside_a_launcher_is_refused(self) -> None:
        session_dir = self.start_run("owned", 20_000)
        _ = self.run_command(
            "start-phase",
            "--session-dir",
            str(session_dir),
            "--phase-id",
            "3",
            "--phase-title",
            "Retry handling",
            at=20_010,
        )
        failure = self.run_unowned_command(
            "start-pass",
            "--session-dir",
            str(session_dir),
            "--pass-kind",
            "review",
            "--activity",
            "reviewing by hand",
            "--called-task",
            "direct.review",
            "--called-family",
            "codex",
            "--called-model",
            "gpt-called",
            at=20_020,
        )
        self.assertNotEqual(failure.returncode, 0)
        self.assertIn("launcher", failure.stderr)
        self.assertIn("Launch the work through assign.sh.", failure.stderr)
        history = self.history_dir / "runs" / "owned.jsonl"
        self.assertNotIn("pass_started", history.read_text(encoding="utf-8"))

    def test_finish_pass_outside_a_launcher_only_cancels_an_orphan(self) -> None:
        session_dir = self.start_run("orphan", 20_000)
        self.start_phase_and_pass(session_dir, 20_010)
        slot, passed = next(iter(self.pass_slots(session_dir).items()))
        status = session_dir / f"{slot}_status"
        atomic_file.write_text_atomic(status, "running\n")
        instance = str(passed["instance_id"])
        progress_history.save_dispatch_delivery(session_dir, instance, pass_recorder.DispatchDelivery("", instance, "",
            actions=pass_recorder.CompletionActions(status_file=str(status))))
        unowned = self.run_unowned_command(
            "finish-pass", "--session-dir", str(session_dir), "--status", "completed", at=20_030
        )
        self.assertNotEqual(unowned.returncode, 0)
        self.assertIn("killed a launcher, or a launcher ended before its prompt arrived", unowned.stderr)
        wrong_status = self.run_unowned_command(
            "finish-pass",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            "--orphaned-launcher",
            at=20_040,
        )
        self.assertNotEqual(wrong_status.returncode, 0)
        self.assertIn("that the unit director killed or that ended before its prompt arrived, so it takes --status canceled",
                      wrong_status.stderr)
        self.assertEqual(status.read_text(), "running\n")
        canceled = self.run_unowned_command(
            "finish-pass",
            "--session-dir",
            str(session_dir),
            "--status",
            "canceled",
            "--orphaned-launcher",
            at=20_050,
        )
        self.assertEqual(canceled.returncode, 0, canceled.stderr)
        self.assertEqual(status.read_text(), "error\n")
        history = (self.history_dir / "runs" / "orphan.jsonl").read_text(encoding="utf-8")
        self.assertIn('"status":"canceled"', history.replace(" ", ""))
        repeated = self.run_unowned_command(
            "finish-pass",
            "--session-dir",
            str(session_dir),
            "--status",
            "canceled",
            "--orphaned-launcher",
            at=20_060,
        )
        self.assertNotEqual(repeated.returncode, 0)
        self.assertIn("No pass is open", repeated.stderr)

    def pass_events(self, name: str, event_type: str) -> list[dict[str, object]]:
        return [
            event
            for event in self.read_events(name)
            if event.get("event_type") == event_type
        ]

    def test_last_dispatch_selects_the_new_open_pass_when_the_same_slot_starts_again(self) -> None:
        run = self.start_run("dispatch-history", 20_000, unit_owned=True)
        parent = staff.local_snapshot().unit_by_worktree(remote.local_machine(), self.working_dir)
        assert parent is not None
        worker = fixture_worker("dispatch-worker", parent.id)
        self.start_phase(run, 20_010)
        self.start_slot_pass(run, "impl", "impl", 20_020, "gpt-called", 0,
                             "--worker-id", worker.id, worker_name=worker.name)
        opened, = self.pass_events("dispatch-history", "pass_started")
        self.assertEqual(opened["worker_id"], worker.id)
        current = staff.by_id(worker.id)
        assert current is not None
        self.assertEqual(current.role, staff.KnownWorkerRole("impl"))
        self.finish_slot_pass(run, "impl", "completed", 20_030)
        _ = staff.rename(worker.id, "renamed-worker")
        self.start_slot_pass(run, "impl", "test", 20_040, "gpt-called", 0,
                             "--worker-id", worker.id, worker_name="renamed-worker")
        latest = self.pass_events("dispatch-history", "pass_started")[-1]
        with patch.dict(os.environ, {"ROSTER_RUN_ROOT": str(unit_runs.RUN_ROOT)}):
            dispatch = progress_history.last_dispatch(worker.id)
        self.assertEqual(dispatch, progress_history.RecordedDispatch(
            "test", "3", progress_history.DispatchDetailNotRecorded.UNRECORDED,
            str(run / "phases/3/files"), str(latest["pass_instance_id"]), "active"))

    def test_a_pass_records_a_digest_of_the_configuration_it_ran_under(self) -> None:
        _ = write_registry(self.models_config_file, {"roles": {"worker.implement": "codex:gpt-called:xhigh"}})
        session_dir = self.start_run("digest", 20_000)
        self.start_phase_and_pass(session_dir, 20_010)
        expected = hashlib.sha256(
            self.models_config_file.read_bytes() + self.config_file.read_bytes()
        ).hexdigest()[:12]
        started = self.pass_events("digest", "pass_started")
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0].get("config_digest"), expected)

        # A conf edited between two passes has to move the digest, or grouping by
        # it would compare passes that ran under configurations that differ.
        self.write_interval(240)
        _ = self.run_command(
            "start-pass",
            "--session-dir",
            str(session_dir),
            "--pass-kind",
            "review",
            "--activity",
            "reviewing the retry path",
            "--called-task",
            "direct.review",
            "--called-family",
            "codex",
            "--called-model",
            "gpt-called",
            "--called-effort",
            "high",
            at=20_100,
        )
        started = self.pass_events("digest", "pass_started")
        self.assertEqual(len(started), 2)
        second = cast(str, started[1]["config_digest"])
        self.assertEqual(len(second), 12)
        self.assertNotEqual(second, expected)

    def test_a_pass_records_the_team_worker_that_launched_it(self) -> None:
        """Which of the three members recorded this pass."""
        self.team_slot = "impl"
        session_dir = self.start_run("slot", 23_000)
        self.start_phase_and_pass(session_dir, 23_010)
        started = self.pass_events("slot", "pass_started")
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0].get("team_slot"), "impl")
        owner = fixture_member("showrunner", name="inferred-owner")
        worker = fixture_worker("inferred-worker", owner.id)
        path = session_dir / unit_runs.STATE_FILE
        fields = cast(dict[str, object], json.loads(path.read_text()))
        _ = fields.pop("owner_staff_id", None)
        fields["pass"] = {}
        _ = path.write_text(json.dumps(fields))
        _ = self.run_command("start-pass", "--session-dir", str(session_dir), "--phase-id", "3",
                             "--pass-kind", "review", "--worker-id", worker.id,
                             "--called-task", "inferred", "--activity", "owner inference",
                             "--called-family", "codex", "--called-model", "fixture-model", at=23_100)
        saved = cast(dict[str, object], json.loads(path.read_text()))
        self.assertEqual(saved.get("owner_staff_id"), owner.id)

    def test_a_pass_with_no_worker_records_an_empty_team_slot(self) -> None:
        """Keep unknown workers separate from the impl worker."""
        session_dir = self.start_run("no-slot", 24_000)
        self.start_phase_and_pass(session_dir, 24_010)
        started = self.pass_events("no-slot", "pass_started")
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0].get("team_slot"), "")

    def test_an_unreadable_conf_leaves_the_digest_empty_and_records_the_pass(self) -> None:
        self.models_config_file.unlink()
        session_dir = self.start_run("no-registry", 21_000)
        self.start_phase_and_pass(session_dir, 21_010)
        started = self.pass_events("no-registry", "pass_started")
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0].get("config_digest"), "")

    def test_the_finished_pass_carries_the_worker_that_opened_it(self) -> None:
        """The reader joins on finished events, so the worker has to survive there.

        Taken from the pass record rather than the environment: the phase ends
        under the unit director, which holds no worker at all, and the pass it closes
        still has to name the member that opened it.
        """
        self.team_slot = "review"
        session_dir = self.start_run("slot-finish", 25_000)
        self.start_phase_and_pass(session_dir, 25_010)
        self.team_slot = ""
        _ = self.run_command(
            "finish-phase",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=25_500,
        )
        finished = self.pass_events("slot-finish", "pass_finished")
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0].get("team_slot"), "review")

    def start_phase(self, session_dir: Path, at: int) -> None:
        _ = self.run_command(
            "start-phase",
            "--session-dir",
            str(session_dir),
            "--phase-id",
            "3",
            "--phase-title",
            "Retry handling",
            at=at,
        )

    def run_board(self, session_dir: Path, *arguments: str, at: int) -> None:
        """Drive board.sh on the test's clock, so its stamps and the recorder's
        events sit on one timeline instead of the board landing in the present."""
        environment = os.environ.copy()
        environment["UNIT_NOW_EPOCH"] = str(at)
        _ = subprocess.run(
            ["bash", str(BOARD), arguments[0], str(session_dir), *arguments[1:]],
            check=True,
            capture_output=True,
            env=environment,
        )

    def start_slot_pass(
        self,
        session_dir: Path,
        slot: str,
        pass_kind: str,
        at: int,
        called_model: str = "gpt-called",
        fix_pass: int = 0,
        *extra: str,
        worker_name: str = "",
    ) -> None:
        """Open a pass the way one member of a phase team opens its own."""
        self.team_slot = slot
        _ = self.run_command(
            "start-pass",
            "--session-dir",
            str(session_dir),
            "--pass-kind",
            pass_kind,
            "--fix-pass",
            str(fix_pass),
            "--activity",
            f"{slot or 'unslotted'} work",
            "--called-task",
            "direct.implementation",
            "--called-family",
            "codex",
            "--called-model",
            called_model,
            "--called-effort",
            "high",
            *extra,
            *(("--worker-name", worker_name) if worker_name else ()),
            at=at,
        )

    def finish_slot_pass(
        self,
        session_dir: Path,
        slot: str,
        status: str,
        at: int,
    ) -> None:
        self.team_slot = slot
        _ = self.run_command(
            "finish-pass",
            "--session-dir",
            str(session_dir),
            "--status",
            status,
            at=at,
        )

    def pass_slots(self, session_dir: Path) -> dict[str, dict[str, object]]:
        """The recorder's per-slot pass records, as they sit on disk."""
        parsed: object = json.loads(  # pyright: ignore[reportAny]
            (session_dir / "progress_history_state.json").read_text(encoding="utf-8")
        )
        state = cast(dict[str, object], parsed)
        slots = cast(dict[str, object], state["pass"])
        return {slot: cast(dict[str, object], record) for slot, record in slots.items()}

    def demote_to_legacy_pass(self, session_dir: Path, keep_worker: bool) -> None:
        """Rewrite state the way a session that started before workers holds it.

        One pass object under the key rather than a map, and the worker under the
        `team_role` name it was stamped with for a day, which is what every run
        already in flight has on disk when this recorder replaces the old one.
        """
        path = session_dir / "progress_history_state.json"
        parsed: object = json.loads(path.read_text(encoding="utf-8"))  # pyright: ignore[reportAny]
        state = cast(dict[str, object], parsed)
        slots = cast(dict[str, object], state["pass"])
        [record_value] = list(slots.values())
        record = cast(dict[str, object], record_value)
        worker = record.pop("team_slot", "")
        if keep_worker:
            record["team_role"] = worker
        state["pass"] = record
        _ = path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")

    def test_two_slots_hold_a_pass_of_their_own_at_the_same_time(self) -> None:
        """A phase team runs a launcher per slot and the recorder holds them all.

        With a single pass the second launcher to start closed the first, so the
        ledger described whichever member happened to finish last.
        """
        session_dir = self.start_run("two-slots", 40_000)
        self.start_phase(session_dir, 40_010)
        self.start_slot_pass(session_dir, "impl", "impl", 40_020)
        self.start_slot_pass(session_dir, "test", "fix", 40_030)
        slots = self.pass_slots(session_dir)
        self.assertEqual(sorted(slots), ["impl", "test"])
        self.assertEqual(slots["impl"]["status"], "active")
        self.assertEqual(slots["test"]["status"], "active")
        self.assertEqual(
            [
                event.get("team_slot")
                for event in self.pass_events("two-slots", "pass_started")
            ],
            ["impl", "test"],
        )
        self.assertEqual(self.pass_events("two-slots", "pass_finished"), [])

    def test_all_dispatch_roles_record_launcher_arguments_for_each_parent_kind(self) -> None:
        showrunner = fixture_member("showrunner", name="role-owner")
        unit = fixture_member("unit", name="role-unit", parent=showrunner.id)
        unit = staff.set_worktree(unit.id, staff.PresentWorktree(remote.local_machine(), self.working_dir), expected=unit.worktree)
        roles = ("impl", "test", "fix", "review", "astra-designer", "astra-reviewer")
        plan = self.working_dir / "roles.md"
        _ = (self.working_dir / ".unit.toml").write_text('plan = "standby"\nresponsibilities = []\n')
        _ = plan.write_text("## Delegation Context\n\n- **Project started:** 1970-01-01T00:00:00+00:00\n")
        for owner in (showrunner, unit):
            name = f"roles-{owner.kind}"
            session = self.root / name
            _ = self.run_command(
                "start-run", "--session-dir", str(session), "--working-dir", str(self.working_dir),
                "--plan-doc", plan.name, "--main-family", "codex", "--main-model", "gpt-main",
                "--main-session-id", str(owner.current_session), at=41_000,
            )
            self.start_phase(session, 41_010)
            for offset, role in enumerate(roles):
                with self.subTest(parent=owner.kind, role=role):
                    command = ["bash", "assign.sh", role, "prompt with spaces", "--literal=$HOME"]
                    _ = self.run_command(
                        "check-launch", "--session-dir", str(session), "--phase-id", "3",
                        "--pass-kind", role, "--fix-cause", "fixture failed gate", at=41_020 + offset,
                    )
                    self.start_slot_pass(session, "worker", role, 41_030 + offset, "gpt-called", 0,
                                         "--launcher-command", json.dumps(command), worker_name="worker")
                    self.assertEqual(self.pass_slots(session)["worker"]["kind"], role)
                    self.assertEqual(self.pass_slots(session)["worker"]["launcher_command"], command)
                    self.finish_slot_pass(session, "worker", "completed", 41_040 + offset)
            finished = self.pass_events(name, "pass_finished")
            self.assertEqual([event["pass_kind"] for event in finished], list(roles))
            self.assertEqual([event["launcher_command"] for event in finished],
                             [["bash", "assign.sh", role, "prompt with spaces", "--literal=$HOME"] for role in roles])

    def test_repeated_launch_finishes_the_open_pass_with_its_original_task(self) -> None:
        for task in ("worker.impl", "direct.impl"):
            with self.subTest(task=task):
                name = "old-task-" + task
                session = self.start_run(name, 41_000)
                self.start_phase(session, 41_010)
                command = ["bash", "assign.sh", "--role", "implement"]
                self.start_slot_pass(session, "impl", "impl", 41_020, "gpt-called", 0,
                                     "--called-task", task, "--launcher-command", json.dumps(command))
                opened = self.pass_slots(session)["impl"]
                for retry in (task, "worker.implement"):
                    self.start_slot_pass(session, "impl", "impl", 41_030, "gpt-called", 0,
                                         "--called-task", retry)
                    self.assertEqual(self.pass_slots(session)["impl"], opened)
                self.finish_slot_pass(session, "impl", "completed", 41_040)
                finished, = self.pass_events(name, "pass_finished")
                self.assertEqual(finished["pass_instance_id"], opened["instance_id"])
                self.assertEqual(finished["called_task"], task)
                self.assertEqual(finished["launcher_command"], command)

    def test_launcher_recovery_keeps_the_active_pass_and_saved_command(self) -> None:
        for status, finished_at, minutes in (("active", 41_040, 0), ("error", 41_140, 1)):
            with self.subTest(status=status):
                name = "launcher-recovery-" + status
                session = self.start_run(name, 41_000)
                self.start_phase(session, 41_010)
                command = ["bash", "review.sh", "prompt with spaces", "--phase", "3"]
                self.start_slot_pass(session, "review", "review", 41_020, "gpt-called", 0,
                                     "--launcher-command", json.dumps(command), "--launcher-pid", "4321", worker_name="review2")
                active = self.pass_slots(session)["review"]
                self.assertEqual(active.get("launcher_pid"), 4321)
                self.start_slot_pass(session, "review", "review", 41_030, "gpt-new", 0,
                                     "--launcher-pid", "4322", worker_name="review2")
                active["launcher_pid"] = 4322
                self.assertEqual(self.pass_slots(session)["review"], active)
                self.assertEqual(len(self.pass_events(name, "pass_started")), 1)
                self.assertEqual(self.pass_events(name, "pass_finished"), [])
                if status == "error":
                    self.finish_slot_pass(session, "review", "error", 41_080)
                    with patch.object(pass_recorder, "now_epoch", return_value=finished_at):
                        progress_history.complete_dispatch(session, "review", str(active["instance_id"]))
                    finished, = self.pass_events(name, "pass_finished")
                    self.assertEqual(finished["status"], "error")
                else:
                    self.finish_slot_pass(session, "review", "completed", finished_at)
                    finished, = self.pass_events(name, "pass_finished")
                self.assertIn(f"review-worker minutes {minutes},", self.run_command(
                    "review-trial", "--session-dir", str(session), at=finished_at + 1))
                self.assertEqual(finished["pass_instance_id"], active["instance_id"])
                self.assertEqual(finished["launcher_command"], command)
                self.start_slot_pass(session, "review", "review", finished_at + 10, worker_name="review2")
                self.assertNotEqual(self.pass_slots(session)["review"]["instance_id"], active["instance_id"])

    def test_refused_pass_keeps_its_id_for_redispatch_and_finish(self) -> None:
        session = self.start_run("refused-pass", 41_000, staff_owned=True)
        owner = unit_runs.run_owner(self.read_state(session), staff.local_snapshot())
        assert isinstance(owner, staff.StaffRow)
        _ = fixture_worker("implementer", owner.id)
        self.start_phase(session, 41_010)
        self.start_slot_pass(session, "impl", "impl", 41_020, worker_name="implementer")
        identity = self.pass_slots(session)["impl"]["instance_id"]
        with patch.dict(os.environ, {"HOME": str(self.root)}):
            progress_history.mark_pass_refused(session, "implementer")
        self.assertEqual(self.pass_slots(session)["impl"]["status"], "refused")
        self.assertNotIn("finished_at", self.pass_slots(session)["impl"])
        report = self.run_progress(session, at=41_025)
        self.assertNotIn("No pass or activity is open.", report)
        self.assertIn("impl 5s running", report)
        self.start_slot_pass(session, "impl", "impl", 41_030, worker_name="implementer")
        self.assertEqual(self.pass_slots(session)["impl"]["instance_id"], identity)
        self.assertEqual(len(self.pass_events("refused-pass", "pass_started")), 1)
        self.finish_slot_pass(session, "impl", "completed", 41_040)
        self.assertEqual(self.pass_slots(session)["impl"]["status"], "completed")
        self.assertEqual(len(self.pass_events("refused-pass", "pass_finished")), 1)

    def test_stopped_worker_passes_end_as_canceled_and_other_workers_keep_theirs(self) -> None:
        session = self.start_run("canceled-pass", 41_000, staff_owned=True)
        owner = unit_runs.run_owner(self.read_state(session), staff.local_snapshot())
        assert isinstance(owner, staff.StaffRow)
        stopped = fixture_worker("implementer", owner.id)
        _ = fixture_worker("review2", owner.id)
        self.start_phase(session, 41_010)
        self.start_slot_pass(session, "impl", "impl", 41_020, worker_name="implementer")
        self.start_slot_pass(session, "review", "review", 41_030, worker_name="review2")
        status = session / "impl_status"
        atomic_file.write_text_atomic(status, "running\n")
        instance = str(self.pass_slots(session)["impl"]["instance_id"])
        with patch.dict(os.environ, {"HOME": str(self.root)}):
            progress_history.save_dispatch_delivery(session, instance, pass_recorder.DispatchDelivery(
                "", "", "", actions=pass_recorder.CompletionActions(status_file=str(status))))
            self.assertEqual(progress_history.cancel_worker_passes(session, stopped.id), 1)
            self.assertEqual(progress_history.cancel_worker_passes(session, stopped.id), 0)
        self.assertEqual(status.read_text(), "error\n")
        self.assertEqual(self.pass_slots(session)["impl"]["status"], "canceled")
        self.assertEqual(self.pass_slots(session)["review"]["status"], "active")
        finished = self.pass_events("canceled-pass", "pass_finished")
        self.assertEqual([event["status"] for event in finished], ["canceled"])

    def test_detached_run_stop_finalizes_the_assignment_status(self) -> None:
        session = self.start_run("stopped-detached-pass", 41_000, staff_owned=True)
        owner = unit_runs.run_owner(self.read_state(session), staff.local_snapshot())
        assert isinstance(owner, staff.StaffRow)
        stopped = fixture_worker("implementer", owner.id)
        self.start_phase(session, 41_010)
        prompt = session / "impl_prompt.txt"
        atomic_file.write_text_atomic(prompt, "Review the changes.\n")
        status = session / "impl_status"
        with patch.dict(os.environ, {"HOME": str(self.root), progress_history.ASSIGN_STATUS_FILE_ENV: str(status)}):
            instance = progress_history.begin_dispatch(session, slot="impl", phase="3", role="impl",
                worker_name=stopped.name, worker_id=stopped.id, launcher_command=["assign.sh"],
                prompt=prompt, kind="assign", lens="")
            self.assertEqual(status.read_text(), "running\n")
            notice = progress_history.stop_dispatch(session, "impl", instance, stopped, owner.id,
                run_id="detached-1", reason="The supervisor ended before the command.")
        self.assertIsInstance(notice, progress_history.StoppedPassNotice)
        self.assertEqual(self.pass_slots(session)["impl"]["status"], "canceled")
        self.assertEqual(status.read_text(), "canceled\n")

    def test_invalid_launcher_arguments_leave_the_active_pass_unchanged(self) -> None:
        session = self.start_run("invalid-launcher", 41_000)
        self.start_phase(session, 41_010)
        self.start_slot_pass(session, "impl", "impl", 41_020)
        path = session / "progress_history_state.json"
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        for command in ('"bash assign.sh"', '["bash", 3]', '{}', '[', '[]'):
            with self.subTest(command=command):
                result = self.launch_probe(session, "--phase-id", "3", "--launcher-command", command)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--launcher-command", result.stderr)
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertEqual(len(self.pass_events("invalid-launcher", "pass_started")), 1)
        self.assertEqual(self.pass_events("invalid-launcher", "pass_finished"), [])

    def test_dispatch_replaces_the_worker_role(self) -> None:
        session = self.start_run("TEST-staff-role", 41_000)
        self.start_phase(session, 41_010)
        parent = fixture_member("showrunner", name="TEST-role-parent")
        member = staff.ensure_worker(staff.native_id(fixture_runtime_id("TEST-role-worker")), "TEST-worker", parent.id)
        prompt = self.root / "TEST-role-prompt.txt"
        atomic_file.write_text_atomic(prompt, "Read the requested files.\n")
        for index, role in enumerate(("review", "test")):
            with patch.dict(os.environ, {"UNIT_NOW_EPOCH": str(41020 + index * 20)}):
                _ = progress_history.begin_dispatch(session, slot="TEST-worker", phase="3", role=role,
                    worker_name=member.name, worker_id=member.id, launcher_command=["assign.sh"],
                    prompt=prompt, kind="broad", lens="contract")
            current = staff.by_id(member.id)
            assert current is not None
            self.assertEqual(current.to_json().get("role"), role)
            self.finish_slot_pass(session, "TEST-worker", "completed", 41_030 + index * 20)

    def test_dispatch_records_the_called_worker_model(self) -> None:
        session = self.start_run("called-model", 41_000)
        self.start_phase(session, 41_010)
        parent = fixture_member("showrunner", name="called-parent")
        prompt = self.root / "called-prompt.txt"
        atomic_file.write_text_atomic(prompt, "Read the requested files.\n")
        unknown = {"family": "unknown", "model": "unknown", "effort": "unset"}
        cases = (("impl", "worker.implement", progress_history.CalledAgent("codex", "gpt-called", "high"),
                  {"family": "codex", "model": "gpt-called", "effort": "high"}),
                 ("test", "worker.test", progress_history.CALLED_AGENT_NOT_RECORDED, unknown),
                 ("review", "worker.review", progress_history.CALLED_AGENT_NOT_RECORDED, unknown),
                 ("astra-designer", "designer", progress_history.CALLED_AGENT_NOT_RECORDED, unknown),
                 ("astra-reviewer", "design_reviewer", progress_history.CALLED_AGENT_NOT_RECORDED, unknown))
        for index, (slot, task, called, expected) in enumerate(cases):
            member = fixture_worker(slot, parent.id, runtime_id=fixture_runtime_id(f"called-{slot}"))
            with self.subTest(slot=slot), patch.dict(os.environ, {"UNIT_NOW_EPOCH": str(41_020 + index * 20)}):
                _ = progress_history.begin_dispatch(session, slot=slot, phase="3", role=cast(staff.WorkerRole, slot),
                    worker_name=member.name, worker_id=member.id, launcher_command=["assign.sh"],
                    prompt=prompt, kind="broad", lens="contract", called=called)
                started = self.pass_events("called-model", "pass_started")[-1]
                self.assertEqual(started["called_task"], task)
                self.assertEqual(self.pass_slots(session)[slot]["called_task"], task)
                agent = cast(dict[str, object], started["called_agent"])
                self.assertEqual({key: agent[key] for key in expected}, expected)

    def test_dispatch_api_reuses_active_and_completed_passes_after_launcher_loss(self) -> None:
        session = self.start_run("dispatch-api", 41_000)
        self.start_phase(session, 41_010)
        parent = fixture_member("showrunner", name="dispatch-parent")
        member = fixture_worker("impl2", parent.id, runtime_id=fixture_runtime_id("dispatch-worker"))
        prompt = self.root / "dispatch-prompt.txt"
        _ = prompt.write_text("Phase 3 — Retry handling\nRead the requested files.\n")
        command = ["bash", "assign.sh", "impl", str(prompt)]
        with patch.dict(os.environ, {"HOME": str(self.root), "CONF_DIR": str(self.root),
                                     "UNIT_NOW_EPOCH": "41020"}):
            first = progress_history.begin_dispatch(
                session, slot="impl2", phase="3", role="review", worker_name="impl2",
                worker_id=member.id,
                launcher_command=command, prompt=prompt, kind="broad", lens="contract",
            )
            self.assertEqual(self.pass_slots(session)["impl2"].get("launcher_pid"), os.getpid())
            path = session / "progress_history_state.json"
            before = (path.read_bytes(), path.stat().st_mtime_ns)
            resumed = progress_history.begin_dispatch(
                session, slot="impl2", phase="3", role="review", worker_name="impl2",
                worker_id=member.id,
                launcher_command=command, prompt=prompt, kind="broad", lens="contract",
            )
            self.assertEqual(resumed, first)
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
            original_prompt = prompt.read_text()
            for changed_command in (command, [*command, "--reply-file", str(self.root / "summary.txt")]):
                with self.subTest(prompt="changed active content", launcher=changed_command):
                    _ = prompt.write_text(original_prompt + "Read the changed work order.\n")
                    with self.assertRaisesRegex(RuntimeError, "different prompt content"):
                        _ = progress_history.begin_dispatch(
                            session, slot="impl2", phase="3", role="review", worker_name="impl2",
                            worker_id=member.id, launcher_command=changed_command, prompt=prompt,
                            kind="broad", lens="contract")
                    self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
                    _ = prompt.write_text(original_prompt)
            stage_two = self.root / "stage-two-prompt.txt"
            _ = stage_two.write_text("Phase 3 — Retry handling\nComplete the second review stage.\n")
            stage_id = f"{first}-2"
            stage_line = f"Stage 2: Read the unchanged prompt file {json.dumps(str(stage_two))}. DONE {stage_id}"
            progress_history.save_dispatch_delivery(session, first, pass_recorder.DispatchDelivery(
                stage_line, stage_id, str(self.root / "review.md"), str(self.root / "review.ready")))
            before = (path.read_bytes(), path.stat().st_mtime_ns)
            second_stage = progress_history.begin_dispatch(
                session, slot="impl2", phase="3", role="review", worker_name="impl2",
                worker_id=member.id,
                launcher_command=command, prompt=stage_two, kind="broad", lens="contract",
            )
            self.assertEqual(second_stage, first)
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
            self.finish_slot_pass(session, "impl2", "completed", 41_030)
            before = (path.read_bytes(), path.stat().st_mtime_ns)
            finished = progress_history.begin_dispatch(
                session, slot="impl2", phase="3", role="review", worker_name="impl2",
                worker_id=member.id,
                launcher_command=command, prompt=prompt, kind="broad", lens="contract",
            )
            self.assertEqual(finished, first)
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        record = self.pass_slots(session)["impl2"]
        self.assertEqual((record["kind"], record["worker_id"], record["status"]), ("review", member.id, "completed"))
        self.assertEqual(record["launcher_command"], command)
        self.assertEqual(len(self.pass_events("dispatch-api", "pass_started")), 1)
        self.assertEqual(len(self.pass_events("dispatch-api", "pass_finished")), 1)

    def test_a_completion_attempt_preserves_error_for_the_next_assignment(self) -> None:
        session = self.start_run("dispatch-replacement", 41_000)
        self.start_phase(session, 41_010)
        parent = fixture_member("showrunner", name="dispatch-parent")
        member = fixture_worker("impl", parent.id, runtime_id=fixture_runtime_id("dispatch-replacement"))
        prompt = self.root / "replacement-prompt.txt"
        _ = prompt.write_text("Read the requested files.\n")

        def begin() -> str:
            return progress_history.begin_dispatch(session, slot="impl", phase="3", role="impl",
                worker_name=member.name, worker_id=member.id, launcher_command=["assign.sh"],
                prompt=prompt, kind="impl", lens="")

        with patch.dict(os.environ, {"HOME": str(self.root), "CONF_DIR": str(self.root),
                                     "UNIT_NOW_EPOCH": "41020"}):
            predecessor = begin()
            progress_history.complete_dispatch(session, "impl", predecessor, status="error")
            failed_pass = self.pass_slots(session)["impl"]
            progress_history.complete_dispatch(session, "impl", predecessor)
            self.assertEqual(self.pass_slots(session)["impl"], failed_pass)
            self.assertEqual(failed_pass["status"], "error")
            successor = begin()
            self.assertNotEqual(successor, predecessor)
            progress_history.complete_dispatch(session, "impl", successor)
            self.assertEqual(begin(), successor)
        self.assertEqual(len(self.pass_events("dispatch-replacement", "pass_started")), 2)
        self.assertEqual([event["status"] for event in self.pass_events("dispatch-replacement", "pass_finished")],
                         ["error", "completed"])

    def test_reply_completed_checks_the_current_completion_file_and_done_id(self) -> None:
        run = self.start_run("saved-reply", 41_000)
        self.start_phase(run, 41_010)
        prompt = self.root / "review-prompt.txt"
        _ = prompt.write_text("Review the requested files.\n")
        parent = fixture_member("showrunner", name="reply-parent")
        member = fixture_worker("reviewer", parent.id, runtime_id=fixture_runtime_id("saved-reply"))

        def begin() -> str:
            return progress_history.begin_dispatch(run, slot="review", phase="3", role="review",
                worker_name=member.name, worker_id=member.id, launcher_command=["assign.sh"],
                prompt=prompt, kind="broad", lens="contract")

        instance = begin()
        completion_id = f"{instance}-2"
        reply = run / "review.md"
        late_reply = run / f"review_late_{instance}.md"
        progress_history.save_dispatch_delivery(run, instance,
            pass_recorder.DispatchDelivery(f"Review the diff. DONE {completion_id}", completion_id, str(reply)))
        progress_history.complete_dispatch(run, "review", instance, status="error")
        _ = late_reply.write_text(f"Verdict: clear.\nDONE {completion_id}.\n")
        self.assertFalse(progress_history.reply_completed(run, late_reply))
        progress_history.save_hook_completion(run, instance,
            progress_history.HookCompletion("error", str(late_reply), ("A completion action failed.",)))
        _ = reply.write_text(late_reply.read_text())
        self.assertFalse(progress_history.reply_completed(run, reply))
        self.assertTrue(progress_history.reply_completed(run, late_reply))
        for tail in ("The text changed.", f"DONE {instance}", f"DONE {completion_id}\nThe text changed."):
            with self.subTest(tail=tail):
                _ = late_reply.write_text(f"Verdict: clear.\n{tail}\n")
                self.assertFalse(progress_history.reply_completed(run, late_reply))
        late_reply.unlink()
        self.assertFalse(progress_history.reply_completed(run, late_reply))

        _ = late_reply.write_text(f"Verdict: clear.\nDONE {completion_id}\n")
        self.assertNotEqual(begin(), instance)
        self.assertFalse(progress_history.reply_completed(run, late_reply))

    def test_hook_completion_keeps_the_delivery_and_closes_only_its_pass(self) -> None:
        run = self.start_run("hook-completion", 41_000)
        self.start_phase(run, 41_010)
        prompt = self.root / "hook-prompt.txt"
        _ = prompt.write_text("Complete the assigned work.\n")
        instances: dict[str, str] = {}
        for slot in ("impl", "test"):
            instances[slot] = progress_history.begin_dispatch(run, slot=slot, phase="3", role=cast(staff.WorkerRole, slot),
                worker_name=slot, worker_id=staff.StaffId(fixture_runtime_id("hook-" + slot)),
                launcher_command=["assign.sh", "--role", slot], prompt=prompt, kind=slot, lens="")
        delivery = pass_recorder.DispatchDelivery("The exact prompt.", instances["impl"], str(self.root / "reply.txt"),
            actions=pass_recorder.CompletionActions(summary_file=str(self.root / "summary.txt"),
                finish_phase="3", finish_run=True))
        progress_history.save_dispatch_delivery(run, instances["impl"], delivery)
        before = self.pass_slots(run)["test"]
        progress_history.complete_dispatch(run, "impl", instances["impl"])
        progress_history.complete_dispatch(run, "impl", instances["impl"])
        slots = self.pass_slots(run)
        self.assertEqual(slots["impl"]["status"], "completed")
        self.assertEqual(slots["test"], before)
        self.assertEqual(pass_recorder.dispatch_delivery(slots["impl"]), delivery)
        self.assertEqual(slots["impl"]["launcher_command"], ["assign.sh", "--role", "impl"])
        self.assertEqual(len(self.pass_events("hook-completion", "pass_finished")), 1)
        self.assertEqual(self.pass_events("hook-completion", "pass_finished")[0].get("reply_file"), delivery.reply_file)

    def test_dispatch_worker_recovers_the_active_and_completed_worker_without_writes(self) -> None:
        session = self.start_run("dispatch-worker", 41_000)
        self.start_phase(session, 41_010)
        parent = fixture_member("showrunner", name="dispatch-parent")
        member = fixture_worker("impl2", parent.id, runtime_id=fixture_runtime_id("dispatch-worker"))
        prompt = self.root / "retry-prompt.txt"
        _ = prompt.write_text("Phase 3 — Retry handling\nRead the requested files.\n")
        command = ["bash", "assign.sh", "review", str(prompt)]
        with patch.dict(os.environ, {"HOME": str(self.root), "CONF_DIR": str(self.root),
                                     "UNIT_NOW_EPOCH": "41020"}):
            instance = progress_history.begin_dispatch(
                session, slot="test", phase="3", role="review", worker_name="impl2",
                worker_id=member.id,
                launcher_command=command, prompt=prompt, kind="broad", lens="contract",
            )
            for status in ("active", "completed", "phase-completed"):
                with self.subTest(status=status):
                    if status == "completed":
                        self.finish_slot_pass(session, "test", "completed", 41_030)
                    elif status == "phase-completed":
                        _ = self.run_command("finish-phase", "--session-dir", str(session),
                            "--phase-id", "3", "--status", "completed", at=41_040)
                    before = {path: (path.read_bytes(), path.stat().st_mtime_ns)
                              for path in session.rglob("*") if path.is_file()}
                    result = progress_history.dispatch_worker(
                        session, slot="test", phase="3", role="review", prompt=prompt, launcher_command=command,
                    )
                    self.assertEqual(result, pass_recorder.MatchedDispatch("impl2", instance))
                    original_prompt = prompt.read_text()
                    with self.subTest(prompt="changed content"):
                        _ = prompt.write_text(original_prompt + "Read the changed work order.\n")
                        changed = progress_history.dispatch_worker(
                            session, slot="test", phase="3", role="review", prompt=prompt, launcher_command=command)
                        if status == "active":
                            self.assertEqual(changed, pass_recorder.ActiveDispatchPromptConflict("impl2", instance))
                        else:
                            self.assertIsInstance(changed, pass_recorder.NoMatchedDispatch)
                        _ = prompt.write_text(original_prompt)
                    for changed_prompt, changed_command in (
                        (self.root / "different-prompt.txt", command),
                        (prompt, [*command, "--new-dispatch"]),
                    ):
                        result = progress_history.dispatch_worker(
                            session, slot="test", phase="3", role="review",
                            prompt=changed_prompt, launcher_command=changed_command,
                        )
                        self.assertIsInstance(result, pass_recorder.NoMatchedDispatch)
                    self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns)
                                      for path in session.rglob("*") if path.is_file()}, before)
            missing = self.root / "no-recorder-state"
            before_paths = set(self.root.rglob("*"))
            self.assertIsInstance(progress_history.dispatch_worker(
                missing, slot="test", phase="3", role="review", prompt=prompt, launcher_command=command,
            ), pass_recorder.NoMatchedDispatch)
            self.assertEqual(set(self.root.rglob("*")), before_paths)

    def test_fix_dispatch_requires_and_records_the_launcher_repair_metadata(self) -> None:
        session = self.start_run("fix-dispatch", 41_000)
        self.start_phase(session, 41_010)
        prompt = self.root / "repair-prompt.txt"
        _ = prompt.write_text("Phase 3 — Retry handling\nRepair the failed gate.\n")
        command = ["bash", "assign.sh", "--role", "fix", "--prompt", str(prompt)]
        with patch.dict(os.environ, {"HOME": str(self.root), "CONF_DIR": str(self.root),
                                     "UNIT_NOW_EPOCH": "41020"}):
            with self.assertRaisesRegex(SystemExit, "Fix launch has no ledger round"):
                _ = progress_history.begin_dispatch(
                    session, slot="test", phase="3", role="fix", worker_name="fix",
                    worker_id=staff.StaffId(fixture_runtime_id("dispatch-worker")),
                    launcher_command=command, prompt=prompt, kind="implementation", lens="",
                )
            self.assertEqual(self.pass_slots(session), {})
            instance = progress_history.begin_dispatch(
                session, slot="test", phase="3", role="fix", worker_name="fix",
                worker_id=staff.StaffId(fixture_runtime_id("dispatch-worker")),
                launcher_command=command, prompt=prompt, kind="implementation", lens="",
                fix_cause="The recorder gate failed", fix_pass=2, activity="repair the recorder gate",
            )
        record = self.pass_slots(session)["test"]
        self.assertEqual(record["instance_id"], instance)
        self.assertEqual((record["fix_pass"], record["activity"]), (2, "repair the recorder gate"))
        started, = self.pass_events("fix-dispatch", "pass_started")
        self.assertEqual(started["called_task"], "worker.fix")
        self.assertEqual(record["called_task"], "worker.fix")
        self.assertEqual(cast(dict[str, object], started["launch_check"])["fix_cause"], "The recorder gate failed")

    def test_three_slots_each_record_a_start_and_a_finish_of_their_own(self) -> None:
        """The whole team's work reaches the ledger, in the order it happened."""
        session_dir = self.start_run("three-slots", 41_000)
        self.start_phase(session_dir, 41_010)
        for offset, (slot, kind) in enumerate(
            (("impl", "impl"), ("test", "fix"), ("review", "review"))
        ):
            self.start_slot_pass(session_dir, slot, kind, 41_020 + offset)
        for offset, slot in enumerate(("test", "review", "impl")):
            self.finish_slot_pass(session_dir, slot, "completed", 41_100 + offset)
        started = self.pass_events("three-slots", "pass_started")
        self.assertEqual(
            [event.get("team_slot") for event in started],
            ["impl", "test", "review"],
        )
        finished = self.pass_events("three-slots", "pass_finished")
        self.assertEqual(
            [event.get("team_slot") for event in finished],
            ["test", "review", "impl"],
        )
        self.assertEqual(
            {str(event.get("status")) for event in finished},
            {"completed"},
        )
        # Each finish names the window its own slot opened, never a peer's.
        self.assertEqual(
            {
                str(event.get("team_slot")): str(event.get("pass_instance_id"))
                for event in finished
            },
            {
                slot: str(record["instance_id"])
                for slot, record in self.pass_slots(session_dir).items()
            },
        )

    def test_a_slot_reopening_a_pass_interrupts_only_its_own(self) -> None:
        """A stale pass is this slot's problem and nobody else's.

        The peers belong to launchers still waiting on their own agents, so the
        second dispatch of one member must leave their windows untouched.
        """
        session_dir = self.start_run("reopen", 42_000)
        self.start_phase(session_dir, 42_010)
        self.start_slot_pass(session_dir, "impl", "impl", 42_020)
        first_instance = str(self.pass_slots(session_dir)["impl"]["instance_id"])
        self.start_slot_pass(session_dir, "test", "fix", 42_030)
        peer_instance = self.pass_slots(session_dir)["test"]["instance_id"]
        self.start_slot_pass(session_dir, "impl", "fix", 42_040)
        replacement = self.pass_slots(session_dir)["impl"]
        with self.subTest(late_completion=first_instance):
            progress_history.complete_dispatch(session_dir, "impl", first_instance)
            self.assertEqual(self.pass_slots(session_dir)["impl"], replacement)
        finished = self.pass_events("reopen", "pass_finished")
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0].get("team_slot"), "impl")
        self.assertEqual(finished[0].get("status"), "interrupted")
        slots = self.pass_slots(session_dir)
        self.assertEqual(slots["test"]["status"], "active")
        self.assertEqual(slots["test"]["instance_id"], peer_instance)
        self.assertEqual(slots["impl"]["status"], "active")

    def test_a_peer_cannot_finish_the_pass_another_slot_opened(self) -> None:
        """finish-pass answers for the slot the environment names and no other.

        The launcher that finishes is the launcher that started; a member that
        closed a peer's window would end a pass whose agent is still working.
        """
        session_dir = self.start_run("peer-finish", 43_000)
        self.start_phase(session_dir, 43_010)
        self.start_slot_pass(session_dir, "impl", "impl", 43_020)
        self.finish_slot_pass(session_dir, "test", "completed", 43_100)
        self.assertEqual(self.pass_events("peer-finish", "pass_finished"), [])
        self.assertEqual(self.pass_slots(session_dir)["impl"]["status"], "active")

    def test_a_legacy_single_pass_object_still_finishes(self) -> None:
        """A run already in flight keeps the pass it had open.

        Its state holds one pass object instead of a map, so it reads as the
        entry for the slot recorded on it and its launcher closes it exactly as
        it would have.
        """
        session_dir = self.start_run("legacy", 44_000)
        self.start_phase(session_dir, 44_010)
        self.start_slot_pass(session_dir, "impl", "impl", 44_020)
        instance = self.pass_slots(session_dir)["impl"]["instance_id"]
        self.demote_to_legacy_pass(session_dir, keep_worker=True)
        self.finish_slot_pass(session_dir, "impl", "completed", 44_100)
        finished = self.pass_events("legacy", "pass_finished")
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0].get("pass_instance_id"), instance)
        self.assertEqual(finished[0].get("team_slot"), "impl")
        self.assertEqual(self.pass_slots(session_dir)["impl"]["status"], "completed")

    def test_a_legacy_pass_with_no_slot_reads_as_the_empty_slot(self) -> None:
        """State written before the slot field existed carries no slot at all.

        Empty is a slot like any other, so the recorder that opened it without
        one is the recorder that closes it.
        """
        session_dir = self.start_run("legacy-unslotted", 45_000)
        self.start_phase(session_dir, 45_010)
        self.start_slot_pass(session_dir, "", "impl", 45_020)
        instance = self.pass_slots(session_dir)[""]["instance_id"]
        self.demote_to_legacy_pass(session_dir, keep_worker=False)
        self.finish_slot_pass(session_dir, "", "completed", 45_100)
        finished = self.pass_events("legacy-unslotted", "pass_finished")
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0].get("pass_instance_id"), instance)
        self.assertEqual(finished[0].get("team_slot"), "")
        self.assertEqual(self.pass_slots(session_dir)[""]["status"], "completed")

    def test_finishing_a_prepared_run_clears_pointers_for_every_staff_kind(self) -> None:
        unit_run = self.start_run("helper-owner", 45_000, unit_owned=True)
        owner = unit_runs.run_owner(self.read_state(unit_run), staff.snapshot())
        assert isinstance(owner, staff.StaffRow)
        for index, pointer in enumerate((staff.OpenRun(unit_run), staff.NoRun())):
            with self.subTest(pointer=pointer):
                helper = unit_runs.ASTRA_RUN_ROOT / f"helper-{index}"
                helper.mkdir(parents=True)
                if isinstance(pointer, staff.OpenRun):
                    _ = staff.set_run(owner.id, pointer)
                else:
                    _ = staff.clear_run(owner.id, unit_run)
                with patch.object(unit_runs, "RUN_ROOT", self.root / "units"):
                    _ = self.run_command("start-run", "--session-dir", str(helper),
                                         "--working-dir", str(self.working_dir), "--main-session-id", owner.current_session,
                                         "--main-family", "codex", "--main-model", "gpt-main", "--main-effort", "xhigh", at=45_100)
                    self.assertTrue(unit_runs.run_is_open(helper))
                    _ = self.run_command("finish-run", "--session-dir", str(helper), "--status", "completed", at=45_200)
                    self.assertFalse(unit_runs.run_is_open(helper))
                updated = staff.snapshot().by_id(owner.id)
                assert updated is not None
                self.assertEqual(updated.run, pointer)

        kinds: tuple[staff.Kind, ...] = ("producer", "worker", "unit", "showrunner")
        for kind in kinds:
            with self.subTest(kind=kind):
                parent = fixture_member("showrunner", name=f"prepared-parent-{kind}")
                if kind == "worker":
                    parent = fixture_member("unit", name="prepared-unit", parent=parent.id)
                owner = fixture_member(kind, name=f"prepared-{kind}",
                                       parent=parent.id if kind in ("unit", "worker") else None)
                run = unit_runs.RUN_ROOT / f"prepared-{kind}"
                run.mkdir()
                if kind != "worker":
                    _ = staff.set_run(owner.id, staff.OpenRun(run))
                _ = self.run_command(
                    "start-run", "--session-dir", str(run), "--working-dir", str(self.working_dir),
                    "--main-family", "codex", "--main-model", "gpt-main", "--main-effort", "xhigh",
                    "--main-session-id", owner.current_session, at=46_000,
                )
                if kind == "worker":
                    _ = staff.clear_run(parent.id, run)
                for finished_at in (46_200, 46_300):
                    _ = staff.set_run(owner.id, staff.OpenRun(run))
                    _ = self.run_command("finish-run", "--session-dir", str(run),
                                         "--status", "completed", at=finished_at)
                    self.assertIsNone(unit_runs.open_run(owner.current_session))
                    self.assertEqual(self.read_state(run)["status"], "completed")

    def test_finishing_the_run_closes_every_open_slot(self) -> None:
        """A run that stops mid-phase leaves no window open behind it.

        The launchers that would have closed the peers are the processes that
        went away with the run, so the cleanup that ends the phase has to close
        all of them or they stay open in the ledger forever.
        """
        for status in ("stopped", "completed", "error"):
            with self.subTest(status=status):
                name = f"run-end-{status}"
                session_dir = self.start_run(name, 46_000, staff_owned=True)
                owner = staff.by_current_session(fixture_runtime_id(f"main-{name}"))
                assert owner is not None
                self.assertEqual(unit_runs.open_run(owner.current_session), session_dir)
                self.start_phase(session_dir, 46_010)
                for offset, (slot, kind) in enumerate(
                    (("impl", "impl"), ("test", "fix"), ("review", "review"))
                ):
                    self.start_slot_pass(session_dir, slot, kind, 46_020 + offset)
                self.team_slot = ""
                _ = self.run_command(
                    "finish-run",
                    "--session-dir",
                    str(session_dir),
                    "--status",
                    status,
                    at=46_200,
                )
                finished = self.pass_events(name, "pass_finished")
                self.assertEqual(
                    sorted(str(event.get("team_slot")) for event in finished),
                    ["impl", "review", "test"],
                )
                self.assertEqual(
                    {str(event.get("status")) for event in finished},
                    {"interrupted"},
                )
                self.assertEqual(
                    {str(record["status"]) for record in self.pass_slots(session_dir).values()},
                    {"interrupted"},
                )
                self.assertIsNone(unit_runs.open_run(owner.current_session))
                before = self.read_events(name)
                # A retry clears a pointer left by an earlier end attempt.
                _ = staff.set_run(owner.id, staff.OpenRun(session_dir))
                _ = self.run_command("finish-run", "--session-dir", str(session_dir),
                                     "--status", status, at=46_300)
                self.assertIsNone(unit_runs.open_run(owner.current_session))
                self.assertEqual(self.read_events(name), before)

    def test_a_round_gives_every_open_worker_its_own_column(self) -> None:
        """Two agents at work read across one row, not as whichever wrote last."""
        session_dir = self.start_run("live-rows", 47_000)
        self.start_phase(session_dir, 47_010)
        self.start_slot_pass(session_dir, "impl", "impl", 47_020, called_model="gpt-impl")
        self.start_slot_pass(session_dir, "test", "test", 47_030, called_model="gpt-test")
        self.team_slot = ""
        header = self.run_progress(session_dir, 47_100)
        rows = self.table_rows(
            header,
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        # One row, because both workers are working one round. Each carries its
        # own elapsed: they launch together but do not finish together, and a
        # single shared number would hide exactly that.
        self.assertEqual(
            [(row[0], *row[3:5], row[2], row[5]) for row in rows],
            [
                (
                    "Impl",
                    "impl 1m running",
                    "test 1m running",
                    "1m",
                    "running",
                )
            ],
        )
        # The unit director holds no slot, so its report names the window that
        # opened first rather than the one that opened last.
        self.assertIn("▸ **Impl - implementing**", header)

    def test_a_worker_that_says_it_is_held_up_does_not_read_as_working(self) -> None:
        """A worker waiting on its peer has an open window and the peer's clock."""
        session_dir = self.start_run("waiting", 51_000)
        self.start_phase(session_dir, 51_010)
        for slot, kind in (("impl", "impl"), ("test", "test")):
            self.start_slot_pass(session_dir, slot, kind, 51_020)
        self.run_board(
            session_dir, "post", "test", "status",
            "Removing a redundant assertion", at=51_100,
        )
        self.run_board(
            session_dir, "post", "impl", "status",
            "Waiting for the test owner's final edit to land", at=51_110,
        )
        self.team_slot = ""
        rows = self.table_rows(
            self.run_progress(session_dir, 51_200),
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        # Nothing in the pass records separates these two: both windows are
        # open and both clocks read the same. One is sitting on the other, and
        # only what each worker said last can say so.
        self.assertEqual(
            list(rows[-1][3:5]),
            ["impl 3m waiting", "test 3m running"],
        )
        # The board has a kind for it as well as words, and both count: a worker
        # that posted `blocked` said the same thing in the field rather than in
        # the sentence.
        self.run_board(
            session_dir, "post", "test", "blocked",
            "the integration-denial regression has not landed yet", at=51_220,
        )
        rows = self.table_rows(
            self.run_progress(session_dir, 51_300),
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        self.assertEqual(
            list(rows[-1][3:5]),
            ["impl 4m waiting", "test 4m waiting"],
        )

    def test_staggered_launcher_registers_do_not_split_a_round(self) -> None:
        """Two launchers coming up seconds apart is one round, not a row per launch."""
        session_dir = self.start_run("stagger", 46_000)
        self.start_phase(session_dir, 46_010)
        self.start_slot_pass(session_dir, "impl", "impl", 46_020)
        # Each launcher records its opening role.
        # The launchers start in sequence, so their register times differ.
        for offset, slot, role in ((0, "impl", "impl"), (3, "test", "test")):
            self.run_board(session_dir, "post", slot, "register", f"role={role}; up", at=46_020 + offset)
        self.start_slot_pass(session_dir, "test", "test", 46_023)
        self.team_slot = ""
        rows = self.table_rows(
            self.run_progress(session_dir, 50_540),
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        # One row. Before the register/handoff split this rendered a near-empty
        # row per launch, seconds long, ahead of the real one.
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            (rows[0][0], *rows[0][3:5], rows[0][2]),
            (
                "Impl",
                "impl 1h15m running",
                "test 1h15m running",
                "1h15m",
            ),
        )

    def test_a_round_gains_a_row_each_time_its_workers_change_role(self) -> None:
        """Workers recruit each other, and every new shape gets its own row."""
        session_dir = self.start_run("recruit", 49_000)
        self.start_phase(session_dir, 49_010)
        for slot in ("impl", "test"):
            self.run_board(session_dir, "post", slot, "register", "up", at=49_015)
        # Opens one writing and one testing.
        for slot, role in (("impl", "impl"), ("test", "test")):
            self.run_board(session_dir, "role", slot, role, "opening", at=49_020)
        for slot, kind in (("impl", "impl"), ("test", "test")):
            self.start_slot_pass(session_dir, slot, kind, 49_020)
        self.team_slot = ""
        # The test worker is recruited across to write, then both converge on
        # review.
        self.run_board(session_dir, "role", "test", "impl", "recruited", at=49_320)
        for slot in ("impl", "test"):
            self.run_board(session_dir, "role", slot, "review", "converging", at=49_620)
        header = self.run_progress(session_dir, 49_800)
        rows = self.table_rows(
            header,
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        # One round, three shapes. The label names the round once: a repeat on
        # the continuation rows would read as three rounds rather than as one
        # team moving, and the result belongs to the round, so it sits on the
        # row that closes it.
        self.assertEqual(
            [(row[0], *row[3:5], row[2]) for row in rows],
            [
                ("Impl", "impl 5m done", "test 5m done", "5m"),
                ("", "impl 5m done", "impl 5m done", "5m"),
                ("", "review 3m running", "review 3m running", "3m"),
            ],
        )
        # A continuation row names the movement that opened it in its result
        # cell, so the reader is not left diffing two rows of cells to find
        # where the team moved; the round's tally still sits on the closing
        # row, after the movement that opened it.
        self.assertEqual(
            [row[5] for row in rows],
            [
                "",
                "Agent 2 → impl",
                "Agent 1 → review, Agent 2 → review; running",
            ],
        )
        # Which worker is in which worker sits under the table, once, and the
        # unit director is left out of it -- the reader is the unit director. Each
        # worker carries its last board line and that line's age, because a role
        # alone -- and an open pass window, which grows either way -- cannot say
        # whether a worker is working or has been silent since it took the role.
        for label, slot in (("Agent 1", "impl"), ("Agent 2", "test")):
            self.assertIn(
                f"- **{label}** ({slot}) gpt-called high · 3m ago · handoff: converging",
                header,
            )

    def test_a_role_reannouncement_does_not_split_a_round(self) -> None:
        """A handoff that re-states the role its slot already holds is not a movement.

        What live runs write: each worker opens with a `board.sh role` seconds
        after its launcher registered the same role, and a worker routes narration
        through `role` because it is the command that takes a note. Every such
        line used to open a near-empty row whose columns matched the row above.
        """
        session_dir = self.start_run("reannounce", 52_000)
        self.start_phase(session_dir, 52_010)
        # The test slot is recruited to write from second zero, the shape
        # fe9ae569 ran: its launcher registers role=impl and its pass kind is
        # impl, so the role it holds is not the one its slot name suggests.
        for offset, slot, kind in ((0, "impl", "impl"), (3, "test", "impl")):
            self.run_board(
                session_dir, "post", slot, "register", f"role={kind}; up", at=52_020 + offset
            )
            self.start_slot_pass(session_dir, slot, kind, 52_020 + offset)
        # The opening announcements, a second apart, each naming the role the
        # register already stamped.
        for offset, slot, kind in ((15, "impl", "impl"), (16, "test", "impl")):
            self.run_board(session_dir, "role", slot, kind, "opening task", at=52_020 + offset)
        # Narration routed through `role`, minutes apart, role unchanged.
        self.run_board(session_dir, "role", "test", "impl", "rechecking storage", at=53_500)
        self.run_board(session_dir, "role", "test", "impl", "validating exports", at=54_100)
        self.team_slot = ""
        rows = self.table_rows(
            self.run_progress(session_dir, 54_400),
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        # One row: nothing moved, so nothing splits.
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            (rows[0][0], *rows[0][3:5]),
            ("Impl", "impl 39m running", "impl 39m running"),
        )

    def test_movements_seconds_apart_are_one_row(self) -> None:
        """Workers converging one `board.sh role` at a time is one movement.

        The calls land seconds apart because the workers run in sequence, and a
        boundary per call would put a near-empty row on each. One boundary, and
        the roles the later calls carry describe the row from its start.
        """
        session_dir = self.start_run("converge", 55_000)
        self.start_phase(session_dir, 55_010)
        for slot, role in (("impl", "impl"), ("test", "test")):
            self.run_board(session_dir, "post", slot, "register", f"role={role}; up", at=55_020)
            self.start_slot_pass(session_dir, slot, role, 55_020)
        for offset, slot in ((300, "impl"), (302, "test")):
            self.run_board(session_dir, "role", slot, "review", "converging", at=55_020 + offset)
        self.team_slot = ""
        rows = self.table_rows(
            self.run_progress(session_dir, 55_500),
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        self.assertEqual(
            [(row[0], *row[3:5], row[5]) for row in rows],
            [
                ("Impl", "impl 5m done", "test 5m done", ""),
                (
                    "",
                    "review 3m running",
                    "review 3m running",
                    "Agent 1 → review, Agent 2 → review; running",
                ),
            ],
        )

    def run_gate(
        self,
        session_dir: Path,
        text: str,
        started_at: int,
        finished_at: int | None,
        passed: bool = True,
    ) -> None:
        """One verification command, recorded the way the unit director runs it."""
        _ = self.run_command(
            "start-activity",
            "--session-dir",
            str(session_dir),
            "--label",
            "Verification",
            "--activity",
            text,
            at=started_at,
        )
        if finished_at is None:
            return
        _ = self.run_command(
            "finish-activity",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed" if passed else "error",
            "--result",
            "pass" if passed else "fail",
            at=finished_at,
        )

    def test_a_verification_block_is_one_row_with_its_gates_beneath(self) -> None:
        """Gates run one command at a time, and a row per command was noise.

        The pattern a live run rendered as seven anonymous rows: two gates
        fail, the unit director repairs, the reruns pass. One row tells the
        block's outcome; the notes under the table name each gate, with a
        retry folded into the gate it reran rather than listed as a fresh one.
        """
        base = 70_000
        session_dir = self.start_run("gates", base - 100)
        self.start_phase(session_dir, base - 50)
        self.run_gate(session_dir, "test hana", base, base + 30, passed=False)
        self.run_gate(session_dir, "test hana_catalyst", base + 31, base + 36)
        self.run_gate(session_dir, "test hana_catalyst identity", base + 37, base + 39)
        self.run_gate(session_dir, "lint hana", base + 40, base + 47, passed=False)
        self.run_gate(session_dir, "lint hana_catalyst", base + 48, base + 49)
        self.run_gate(session_dir, "test hana", base + 107, base + 170)
        self.run_gate(session_dir, "lint hana", base + 171, base + 182)
        self.run_gate(session_dir, "doc hana", base + 200, None)
        self.team_slot = ""
        header = self.run_progress(session_dir, base + 212)
        rows = self.table_rows(
            header,
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        self.assertEqual(
            [(row[0], row[2], *row[3:5], row[5]) for row in rows],
            [("Verification", "3m", "-", "-", "gate 6 running")],
        )
        for line in (
            "- **Verification** (unit director) · 6 gates:",
            "  - ✗→✓ test hana · 30s failed · passed on rerun 1m",
            "  - ✓ test hana_catalyst · 5s",
            "  - ✓ test hana_catalyst identity · 2s",
            "  - ✗→✓ lint hana · 7s failed · passed on rerun 11s",
            "  - ✓ lint hana_catalyst · 1s",
            "  - ▸ doc hana · running 12s",
        ):
            self.assertIn(line, header)

    def test_a_finished_verification_block_reports_its_retries(self) -> None:
        """The Result cell alone answers whether verification went clean."""
        base = 74_000
        session_dir = self.start_run("gates-done", base - 100)
        self.start_phase(session_dir, base - 50)
        self.run_gate(session_dir, "test hana", base, base + 30, passed=False)
        self.run_gate(session_dir, "lint hana", base + 40, base + 47)
        self.run_gate(session_dir, "test hana", base + 107, base + 170)
        # A pass keeps the report alive once the gates are over; the block
        # stays a closed stage beside it.
        self.start_slot_pass(session_dir, "test", "review", base + 300)
        self.team_slot = ""
        header = self.run_progress(session_dir, base + 360)
        rows = self.table_rows(
            header,
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        self.assertEqual(
            [(row[0], row[5]) for row in rows],
            [("Verification", "1 failed, reran clean"), ("Review", "running")],
        )
        self.assertIn("- **Verification** (unit director) · 2 gates:", header)

    def test_a_second_round_is_a_second_row(self) -> None:
        """A repair round is a row of its own, named by the number it carries."""
        session_dir = self.start_run("rounds", 48_000)
        self.start_phase(session_dir, 48_010)
        for slot, kind in (("impl", "impl"), ("test", "test")):
            self.start_slot_pass(session_dir, slot, kind, 48_020)
            self.finish_slot_pass(session_dir, slot, "completed", 48_200)
        self.start_slot_pass(session_dir, "impl", "fix", 48_300, fix_pass=1)
        self.team_slot = ""
        header = self.run_progress(session_dir, 48_400)
        rows = self.table_rows(
            header,
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        self.assertEqual(
            [(row[0], row[3], row[5]) for row in rows],
            [("Impl", "impl 3m done", "clean"), ("Fix 1", "fix 1m running", "running")],
        )

    def test_finish_pass_ignores_awake_seconds_from_an_older_launcher(self) -> None:
        """A launcher started before the flag was retired still finishes its pass."""
        session_dir = self.start_run("older-launcher", 22_000)
        self.start_phase_and_pass(session_dir, 22_010)
        _ = self.run_command(
            "finish-pass",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            "--agent-awake-seconds",
            "2100",
            at=22_200,
        )
        finished = self.pass_events("older-launcher", "pass_finished")
        self.assertEqual(len(finished), 1)
        self.assertNotIn("agent_awake_seconds", finished[0])

    def test_aggregate_reports_raw_and_calibrated_error_fields(self) -> None:
        self.complete_historical_run(0)
        output = self.run_command("aggregate", "--percent", "65", at=30_000)
        parsed: object = json.loads(output)  # pyright: ignore[reportAny]
        aggregate = cast(dict[str, object], parsed)
        groups = cast(list[object], aggregate["groups"])
        self.assertEqual(len(groups), 1)
        group = cast(dict[str, object], groups[0])
        self.assertEqual(group["sample_count"], 1)
        self.assertIn("median_raw_absolute_error_percentage_points", group)
        self.assertIn("median_suggested_absolute_error_percentage_points", group)
        self.assertIn("median_reported_absolute_error_percentage_points", group)

    def test_override_requires_and_records_reason(self) -> None:
        for index in range(5):
            self.complete_historical_run(index)

        started_at = 20_000
        session_dir = self.start_run("override", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        _ = self.run_command(
            "calibrate",
            "--session-dir",
            str(session_dir),
            "--candidate-percent",
            "65",
            at=started_at + 100,
        )
        failure = self.run_failing_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--raw-percent",
            "65",
            "--percent",
            "35",
            "--activity",
            "correcting retry recovery",
            at=started_at + 100,
        )
        self.assertNotEqual(failure.returncode, 0)
        self.assertIn("--override-reason is required", failure.stderr)

        reason = "three of four recovery checks now pass"
        _ = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--raw-percent",
            "65",
            "--percent",
            "35",
            "--activity",
            "correcting retry recovery",
            "--override-reason",
            reason,
            at=started_at + 100,
        )
        history_file = self.history_dir / "runs" / "override.jsonl"
        parsed_events: list[dict[str, object]] = []
        for line in history_file.read_text(encoding="utf-8").splitlines():
            parsed: object = json.loads(line)  # pyright: ignore[reportAny]
            parsed_events.append(cast(dict[str, object], parsed))
        progress_events = [
            event for event in parsed_events if event.get("event_type") == "progress_reported"
        ]
        self.assertEqual(len(progress_events), 1)
        progress_event = progress_events[0]
        self.assertEqual(progress_event["decision_source"], "override")
        self.assertEqual(progress_event["override_reason"], reason)
        self.assertEqual(progress_event["suggested_percent"], 25)
        self.assertEqual(progress_event["suggested_adjustment_percentage_points"], -40)
        self.assertEqual(progress_event["reported_adjustment_percentage_points"], -30)

    def test_neighbouring_percents_in_one_stage_draw_one_steady_eta(self) -> None:
        """A few points' change in the entered percent moves the ETA a little.

        Calibrating on the exact number gave the SWING_REPORTS history's four
        neighbouring entries suggestions of 40, 20, 55 and 15, so an hour into
        the phase the ETA read 08:03, 10:33, 07:22 and 12:13 for one unchanged
        state of the work. Drawn from the stage's history around each number,
        the four land within one five-point step and half an hour of each other.
        """
        self.seed_calibration_history("swing", "implementation", SWING_REPORTS)
        started_at = 20_000
        session_dir = self.start_run("current", started_at)
        self.start_phase_and_pass(session_dir, started_at)

        ticks = [
            self.calibrate_and_report(
                session_dir, raw_percent, "implementation", at=started_at + 3_600
            )
            for raw_percent in (78, 82, 84, 86)
        ]

        self.assertEqual(
            ticks,
            [
                (30, "today 08:53"),
                (30, "today 08:53"),
                (35, "today 08:24"),
                (35, "today 08:24"),
            ],
        )

    def test_calibration_draws_on_the_stage_the_phase_has_reached(self) -> None:
        """An 84 entered during closure is nearly done; one during implementation
        is not. The named stage's history decides the suggestion, and a report at
        another stage refuses a calibration drawn for this one."""
        self.seed_calibration_history("swing", "implementation", SWING_REPORTS)
        self.seed_calibration_history("closing", "closure", ((84, 80),))
        started_at = 20_000
        session_dir = self.start_run("current", started_at)
        self.start_phase_and_pass(session_dir, started_at)

        self.assertEqual(
            self.calibrate_and_report(session_dir, 84, "closure", at=started_at + 3_600),
            (80, "today 06:48"),
        )
        self.assertEqual(
            self.calibrate_and_report(
                session_dir, 84, "implementation", at=started_at + 3_660
            ),
            (35, "today 08:27"),
        )

        _ = self.run_command(
            "calibrate",
            "--session-dir",
            str(session_dir),
            "--candidate-percent",
            "84",
            "--cap-stage",
            "implementation",
            at=started_at + 3_720,
        )
        failure = self.run_failing_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "50",
            "--project-percent",
            "50",
            "--phase-raw-percent",
            "84",
            "--phase-percent",
            "35",
            "--cap-stage",
            "closure",
            "--activity",
            "running the last gates",
            at=started_at + 3_720,
        )
        self.assertNotEqual(failure.returncode, 0)
        self.assertIn("drawn for stage implementation, not closure", failure.stderr)


    def test_eta_is_omitted_at_both_endpoints(self) -> None:
        """0% offers no rate to extend, and 100% leaves nothing to extend it over."""
        started_at = 40_000
        session_dir = self.start_run("endpoints", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        unstarted = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "0",
            "--project-percent",
            "0",
            "--phase-raw-percent",
            "0",
            "--phase-percent",
            "0",
            "--cap-stage",
            "implementation",
            "--activity",
            "reading the work order",
            at=started_at + 100,
        )
        self.assertIn("| Project |   0 | 00:01:40 ", unstarted)
        self.assertIn("| Phase 3 |   0 | 00:01:40 ", unstarted)
        self.assertNotIn("today", unstarted)

        finished = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "100",
            "--project-percent",
            "100",
            "--phase-raw-percent",
            "100",
            "--phase-percent",
            "100",
            "--cap-stage",
            "complete",
            "--activity",
            "closing the phase",
            at=started_at + 200,
        )
        self.assertIn("| Project | 100 | 00:03:20 ", finished)
        self.assertIn("| Phase 3 | 100 | 00:03:20 ", finished)
        self.assertNotIn("today", finished)


    def test_findings_refuses_fewer_than_two_stalled_rounds(self) -> None:
        _ = self.config_file.write_text(
            STANDARD_CONFIG.replace("stalled_rounds=2", "stalled_rounds=1"),
            encoding="utf-8",
        )
        result = invoke_findings(
            ["gate", "--session-dir", str(self.root / "session")],
            {**os.environ, "CONF_DIR": str(self.root)},
            self.working_dir,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("stalled_rounds", result.stderr)
        self.assertIn("outside range 2..", result.stderr)

    def write_full_config(self) -> None:
        """findings.py refuses every convergence limit it cannot read."""
        _ = write_config_fixture(
            self.config_file,
            "\n".join(
                (
                    "# whole: 1..", "unit_progress_interval_seconds=180",
                    "# whole: 1..", "min_repair_budget=3",
                    "# range: 5e-324..", "repair_rounds_per_finding=0.5",
                    "# whole: 1..", "runaway_rounds=5",
                    "# whole: 1..", "max_fix_attempts=2",
                    "# whole: 1..", "max_reopens=2",
                    "# whole: 2..", "stalled_rounds=2",
                    "# whole: 1..", "max_consecutive_same_kind_passes=3",
                    "# whole: 0..", "max_review_cancellations=1",
                    "# whole: 1..", "routing_from_round=4",
                    "# whole: 1..", "review_after_failed_fixes=2",
                    "",
                )
            ) + DIRECT_DISPLAY_SETTINGS,
        )

    def run_findings(self, session_dir: Path, *arguments: str, at: int) -> str:
        environment = os.environ.copy()
        environment["UNIT_HISTORY_DIR"] = str(self.history_dir)
        environment["CONF_DIR"] = str(Path(self.config_file).parent)
        environment["TZ"] = "UTC"
        environment["USER_ZONE"] = "UTC"
        environment["UNIT_NOW_EPOCH"] = str(at)
        if arguments and arguments[0] == "dispatch":
            arguments = (*arguments, "--accepted-checks", "none: fixture has no accepted caller")
        result = invoke_findings([*arguments, "--session-dir", str(session_dir)], environment, Path.cwd())
        result.check_returncode()
        return result.stdout.strip()

    def run_pass(
        self,
        session_dir: Path,
        kind: str,
        fix_pass: int,
        activity: str,
        started_at: int,
        finished_at: int,
    ) -> None:
        _ = self.run_command(
            "start-pass",
            "--session-dir",
            str(session_dir),
            "--pass-kind",
            kind,
            "--fix-pass",
            str(fix_pass),
            "--activity",
            activity,
            "--called-task",
            "direct.implementation",
            "--called-family",
            "codex",
            "--called-model",
            "gpt-called",
            "--called-effort",
            "high",
            at=started_at,
        )
        _ = self.run_command(
            "finish-pass",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=finished_at,
        )

    def read_events(self, name: str) -> list[dict[str, object]]:
        path = self.history_dir / "runs" / f"{name}.jsonl"
        events: list[dict[str, object]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            parsed: object = json.loads(line)  # pyright: ignore[reportAny]
            events.append(cast(dict[str, object], parsed))
        return events

    def read_state(self, session_dir: Path) -> dict[str, object]:
        state_text = (session_dir / "progress_history_state.json").read_text(
            encoding="utf-8"
        )
        parsed: object = json.loads(state_text)  # pyright: ignore[reportAny]
        return cast(dict[str, object], parsed)

    def table_rows(self, rendered: str, header: list[str]) -> list[list[str]]:
        rows = [
            [cell.strip() for cell in line.removeprefix("| ").removesuffix(" |").split(" | ")]
            for line in rendered.splitlines()
            if line.startswith("| ") and set(line) - set("|-: ")
        ]
        return rows[rows.index(header) + 1 :]

    def test_a_running_round_reports_the_role_each_worker_holds_now(self) -> None:
        """One column per worker, showing the role it holds right now."""
        self.write_full_config()
        started_at = 60_000
        session_dir = self.start_run("team", started_at)
        _ = self.run_command(
            "start-phase",
            "--session-dir",
            str(session_dir),
            "--phase-id",
            "4",
            "--phase-title",
            "Adapter wiring",
            at=started_at,
        )
        # Drive the board through board.sh rather than writing board.log by
        # hand: what is under test is that the writer and the reader agree on a
        # format, which a hand-written fixture would assert nothing about.
        for slot in ("impl", "test"):
            self.run_board(session_dir, "post", slot, "register", "up", at=started_at + 1)
            self.run_board(session_dir, "role", slot, slot, "opening", at=started_at + 2)
        # The test worker gets recruited into implementation: the slot keeps its
        # identity and its column, and only the role in the cell changes.
        self.run_board(session_dir, "role", "test", "impl", "recruited", at=started_at + 3)
        self.start_slot_pass(session_dir, "impl", "impl", started_at + 10)
        self.team_slot = ""
        header = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "40",
            "--project-percent",
            "40",
            "--phase-raw-percent",
            "40",
            "--phase-percent",
            "40",
            "--cap-stage",
            "implementation",
            "--activity",
            "wiring the adapter",
            at=started_at + 300,
        )
        rows = self.table_rows(
            header,
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        # The recruited test worker reads `impl` under Agent 2: the worker keeps its
        # identity and its column, and only the role in the cell moves. It has
        # registered without opening a pass yet, so it reports the role the
        # board knows and no duration, which is the part that is genuinely
        # unknown -- not a dash, which would read as idle.
        self.assertEqual(
            [rows[0][0], *rows[0][3:5]], ["Impl", "impl 4m running", "impl"]
        )

    def test_a_closed_round_keeps_the_roles_of_its_passless_workers(self) -> None:
        """A finished round still names what its test worker was doing."""
        started_at = 62_000
        session_dir = self.start_run("closed", started_at)
        self.start_phase(session_dir, started_at)
        for slot in ("impl", "test"):
            self.run_board(session_dir, "post", slot, "register", "up", at=started_at + 1)
            self.run_board(session_dir, "role", slot, slot, "opening", at=started_at + 2)
        # One worker records a pass here; the other is board-only for this round,
        # which is what the closed round has to keep reporting.
        self.start_slot_pass(session_dir, "impl", "impl", started_at + 10)
        self.finish_slot_pass(session_dir, "impl", "completed", started_at + 310)
        # A repair round opens behind it, so the closed round is read as history
        # -- which is the case the reader was seeing collapse to a solo pass.
        self.start_slot_pass(session_dir, "impl", "fix", started_at + 320, fix_pass=1)
        self.team_slot = ""
        rows = self.table_rows(
            self.run_progress(session_dir, started_at + 400),
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        # The board knows this role after the round closes exactly as it did
        # while the round ran. Blanking it once the round ends would render
        # every finished round as a solo pass and lose the shape the team
        # worked in.
        self.assertEqual(
            [rows[0][0], *rows[0][3:5]], ["Impl", "impl 5m done", "test"]
        )

    def test_each_worker_reports_its_last_board_line_and_its_age(self) -> None:
        """The note under the table says what each worker said, and how long ago."""
        started_at = 63_000
        session_dir = self.start_run("narration", started_at)
        self.start_phase(session_dir, started_at)
        # `test` is board-only: it registers and narrates but opens no pass.
        self.run_board(session_dir, "post", "test", "register", "up", at=started_at + 1)
        # `impl` opens a pass before it has posted anything, which is the case
        # the note has to name rather than leave looking like a worker at work.
        self.start_slot_pass(session_dir, "impl", "impl", started_at + 10)
        self.team_slot = ""
        self.assertIn(
            "- **Agent 1** (impl) gpt-called high · no board line yet",
            self.run_progress(session_dir, started_at + 30),
        )
        self.run_board(
            session_dir, "post", "test", "status", "writing the token race test", at=started_at + 60
        )
        self.run_board(
            session_dir, "post", "impl", "status", "rerunning the scoped test", at=started_at + 120
        )
        header = self.run_progress(session_dir, started_at + 300)
        # The age is the whole point: a worker four minutes into one activity and a
        # worker that has said nothing read differently, where two identical role
        # words in the table do not.
        self.assertIn("- **Agent 1** (impl) gpt-called high · 3m ago · rerunning the scoped test", header)
        self.assertIn("- **Agent 2** (test) · 4m ago · writing the token race test", header)

    def test_board_note_reads_the_character_limit_on_each_report(self) -> None:
        session = self.start_run("note-limit", 63_000)
        self.start_phase(session, 63_000)
        self.run_board(session, "post", "test", "register", "up", at=63_001)
        self.start_slot_pass(session, "impl", "impl", 63_002)
        self.team_slot = ""
        message = "a" * 73
        self.run_board(session, "post", "test", "status", message, at=63_003)

        for limit, expected in ((72, "a" * 71 + "…"), (9, "a" * 8 + "…"), (901, "status")):
            with self.subTest(limit=limit):
                _ = write_config_fixture(self.config_file, f"board.max_note_chars={limit}\n")
                header = self.run_progress(session, 63_030)
                note = next(line for line in header.splitlines() if "(test)" in line and "ago" in line)
                self.assertEqual(note.rsplit(" · ", 1)[-1], expected)

    def test_a_finished_worker_keeps_its_own_last_words_under_the_launcher_done(self) -> None:
        """The launcher's exit post names the kind; the worker's narration names the work."""
        started_at = 64_000
        session_dir = self.start_run("ownwords", started_at)
        self.start_phase(session_dir, started_at)
        for slot in ("impl", "test"):
            self.run_board(session_dir, "post", slot, "register", "role=fix; up", at=started_at + 1)
            self.start_slot_pass(session_dir, slot, "fix", started_at + 10, fix_pass=1)
        self.run_board(
            session_dir, "post", "test", "status", "hana_catalyst tests 240 passed", at=started_at + 200
        )
        # Assign marks its exit message as a launcher message.
        # The report must retain the worker's last message.
        self.run_board(
            session_dir,
            "post",
            "test",
            "done",
            "launcher: fix finished; summary at impl_summary_test.txt",
            at=started_at + 260,
        )
        # `impl` never narrated, so the launcher's words are all there are.
        self.run_board(
            session_dir,
            "post",
            "impl",
            "done",
            "launcher: fix finished; summary at impl_summary_impl.txt",
            at=started_at + 270,
        )
        self.team_slot = ""
        header = self.run_progress(session_dir, started_at + 300)
        self.assertIn(
            "- **Agent 2** (test) gpt-called high · 40s ago · done: hana_catalyst tests 240 passed", header
        )
        self.assertIn(
            "- **Agent 1** (impl) gpt-called high · 30s ago · done: fix finished; summary at impl_summary_impl.txt",
            header,
        )

    def test_a_worker_finished_over_ten_minutes_ago_drops_out_of_the_report(self) -> None:
        """Only the report's worker lines drop it; a worker still at work stays."""
        started_at = 65_000
        session_dir = self.start_run("finished", started_at)
        self.start_phase(session_dir, started_at)
        for slot in ("impl", "test"):
            self.run_board(session_dir, "post", slot, "register", "role=fix; up", at=started_at + 1)
            self.start_slot_pass(session_dir, slot, "fix", started_at + 10, fix_pass=1)
        for slot in ("impl", "test"):
            self.finish_slot_pass(session_dir, slot, "completed", started_at + 310)
        # A second round opens for test alone, so impl's round is over.
        self.start_slot_pass(session_dir, "test", "fix", started_at + 320, fix_pass=2)
        self.team_slot = ""

        def report(at: int) -> str:
            return self.run_command(
                "progress", "--session-dir", str(session_dir),
                "--project-raw-percent", "40", "--project-percent", "40",
                "--phase-raw-percent", "30", "--phase-percent", "30",
                "--cap-stage", "implementation", "--activity", "implementing", at=at,
            )

        recent = report(started_at + 400)
        self.assertIn("- **Agent 1** (impl) fix 5m done", recent)
        later = report(started_at + 310 + 601)
        self.assertNotIn("**Agent 1**", later)
        self.assertIn("- **Agent 2** (test) fix", later)

    def broad_review(self, session_dir: Path, lenses: tuple[str, ...], started_at: int) -> None:
        """Both workers write, then the broad review workers one pass per lens.

        Each lens takes the worker review.sh gives it and posts the register line
        the launcher posts, a second apart in the order given.
        """
        workers = {"adversary": "test", "contract": "impl", "craft": "review"}
        self.start_phase(session_dir, started_at)
        for offset, slot in enumerate(("impl", "test")):
            self.start_slot_pass(session_dir, slot, slot, started_at + 10 + offset * 10)
        for offset, slot in enumerate(("impl", "test")):
            self.finish_slot_pass(session_dir, slot, "completed", started_at + 600 + offset * 10)
        for offset, lens in enumerate(lenses):
            at = started_at + 700 + offset
            self.run_board(
                session_dir, "post", workers[lens], "register",
                f"{lens} review up; role=review", at=at,
            )
            self.start_slot_pass(session_dir, workers[lens], "review", at, called_model=f"gpt-{lens}")
        self.team_slot = ""

    def test_a_craft_review_draws_a_third_worker_column(self) -> None:
        """The craft lens sits in `review`, and the table gains Agent 3 for it."""
        started_at = 66_000
        session_dir = self.start_run("craft-column", started_at)
        # The craft lens lands a second ahead of the other two, which must not
        # put a sliver of review in the writers' row.
        self.broad_review(session_dir, ("craft", "adversary", "contract"), started_at)
        header = self.run_progress(session_dir, started_at + 1_000)
        rows = self.table_rows(
            header,
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Agent 3", "Result"],
        )
        self.assertEqual(
            [row[3:] for row in rows],
            [
                ["impl 9m done", "test 9m done", "-", ""],
                [
                    "review 4m running",
                    "review 4m running",
                    "review 5m running",
                    "Agent 1 → review, Agent 2 → review, Agent 3 → review; running",
                ],
            ],
        )
        self.assertIn(
            "- **Agent 3** (review) gpt-craft high · 5m ago · register: craft review up",
            header,
        )

    def test_a_review_without_the_craft_lens_keeps_two_worker_columns(self) -> None:
        """No pass in `review`, no Agent 3: not in the header, not in the note.

        The review worker's board line from an earlier phase outlives that phase,
        and must not put a note line under a table with no column for it.
        """
        started_at = 67_000
        session_dir = self.start_run("two-columns", started_at)
        self.run_board(
            session_dir, "post", "review", "status", "an earlier phase's craft notes",
            at=started_at - 100,
        )
        self.broad_review(session_dir, ("adversary", "contract"), started_at)
        header = self.run_progress(session_dir, started_at + 1_000)
        rows = self.table_rows(
            header,
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        self.assertEqual(
            [row[3:] for row in rows],
            [
                ["impl 9m done", "test 9m done", ""],
                [
                    "review 4m running",
                    "review 5m running",
                    "Agent 1 → review, Agent 2 → review; running",
                ],
            ],
        )
        self.assertNotIn("Agent 3", header)

    def test_a_review2_pass_gets_its_own_progress_column(self) -> None:
        started_at = 67_500
        session_dir = self.start_run("review2-column", started_at)
        self.start_phase(session_dir, started_at)
        self.start_slot_pass(session_dir, "impl", "impl", started_at + 10)
        self.finish_slot_pass(session_dir, "impl", "completed", started_at + 600)
        self.start_slot_pass(
            session_dir, "review2", "review", started_at + 700,
            called_model="gpt-review2",
        )
        self.team_slot = ""

        report = self.run_progress(session_dir, started_at + 1_000)

        rows = self.table_rows(
            report,
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Agent 3", "Result"],
        )
        self.assertTrue(any("review" in row[5] for row in rows))
        self.assertIn(
            "- **Agent 3** (review2) gpt-review2 high",
            report,
        )

    def test_a_fix2_handoff_gets_its_own_progress_column(self) -> None:
        started_at = 67_800
        session_dir = self.start_run("fix2-column", started_at)
        self.start_phase(session_dir, started_at)
        self.start_slot_pass(session_dir, "impl", "fix", started_at + 10, fix_pass=1)
        self.run_board(
            session_dir, "role", "fix2", "fix", "joining repair round",
            at=started_at + 100,
        )
        self.team_slot = ""

        report = self.run_progress(session_dir, started_at + 300)

        rows = self.table_rows(
            report,
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Agent 3", "Result"],
        )
        self.assertTrue(any(row[5] == "fix" for row in rows))
        self.assertIn("- **Agent 3** (fix2)", report)

    def test_review_trial_reports_the_phase_lens_counts_and_review_minutes(self) -> None:
        """The checkpoint notice line: one phase's ux and craft findings and review time."""
        self.write_full_config()
        started_at = 68_000
        session_dir = self.start_run("trial", started_at)
        refused = self.run_failing_command(
            "review-trial", "--session-dir", str(session_dir), at=started_at + 5
        )
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("No phase recorded", refused.stderr)

        # An earlier phase, whose review time and craft finding are not this one's.
        self.start_phase(session_dir, started_at + 10)
        self.start_slot_pass(session_dir, "review", "review", started_at + 20)
        self.finish_slot_pass(session_dir, "review", "completed", started_at + 620)
        _ = self.run_findings(
            session_dir, "open", "--severity", "minor", "--title", "earlier phase",
            "--caught-by", "worker", "--lens", "craft", at=started_at + 630,
        )
        self.team_slot = ""
        _ = self.run_command(
            "finish-phase", "--session-dir", str(session_dir), "--status", "completed",
            at=started_at + 700,
        )

        base = started_at + 1_000
        self.start_phase(session_dir, base)
        # A writer's pass is not review time.
        self.start_slot_pass(session_dir, "impl", "impl", base + 10)
        self.finish_slot_pass(session_dir, "impl", "completed", base + 3_010)
        # Every worker's review counts, whatever its status: 600 + 900 + 1200 s.
        reviews = (("impl", 600, "completed"), ("test", 900, "completed"), ("review", 1_200, "error"))
        for slot, _, _ in reviews:
            self.start_slot_pass(session_dir, slot, "review", base + 3_100)
        for slot, elapsed, status in reviews:
            self.finish_slot_pass(session_dir, slot, status, base + 3_100 + elapsed)
        self.team_slot = ""
        # The UX helper's 350 s counts; the unit director's other work does not.
        for label, opened, closed in (("UX review", 4_400, 4_750), ("Verify", 4_800, 5_300)):
            _ = self.run_command(
                "start-activity", "--session-dir", str(session_dir),
                "--label", label, "--activity", label.lower(), at=base + opened,
            )
            _ = self.run_command(
                "finish-activity", "--session-dir", str(session_dir), at=base + closed,
            )
        for lens in ("ux", "craft", "adversary,craft", "both", "contract"):
            _ = self.run_findings(
                session_dir, "open", "--severity", "minor", "--title", f"raised by {lens}",
                "--caught-by", "worker", "--lens", lens, at=base + 5_400,
            )

        # 3050 s is 50.8 minutes, which rounds to 51 rather than truncating to 50.
        expected = (
            "review trial: ux 1 findings, code 4 findings, review-worker minutes 51, "
            + "ux check minutes 6, ux repair minutes 0"
        )
        self.assertEqual(
            self.run_command("review-trial", "--session-dir", str(session_dir), at=base + 5_500),
            expected,
        )
        _ = self.run_command(
            "finish-phase", "--session-dir", str(session_dir), "--status", "completed",
            at=base + 5_600,
        )
        self.assertEqual(
            self.run_command("review-trial", "--session-dir", str(session_dir), at=base + 5_700),
            expected,
        )

        trial = ("review-trial", "--session-dir", str(session_dir), "--started")
        for offset, code, ux, minutes, check in (
            (3_100, 4, 1, 51, 6), (3_101, 4, 1, 6, 6), (4_401, 4, 1, 0, 0), (5_401, 0, 0, 0, 0),
        ):
            with self.subTest(offset=offset):
                start = datetime.fromtimestamp(base + offset, UTC).isoformat()
                self.assertEqual(self.run_command(*trial, start, at=base + 5_700),
                                 f"review trial: ux {ux} findings, code {code} findings, review-worker minutes {minutes}, "
                                 + f"ux check minutes {check}, ux repair minutes 0")
        for invalid in ("1970-01-01T19:10:00", "invalid", ""):
            with self.subTest(invalid=invalid):
                refusal = self.run_failing_command(*trial, invalid, at=base + 5_700)
                self.assertNotEqual(refusal.returncode, 0)
                self.assertEqual(len(refusal.stderr.splitlines()), 1)
                self.assertIn("--started must be an ISO 8601 time with a zone", refusal.stderr)

    def test_review_trial_reports_the_parked_phase_findings_and_review_minutes(self) -> None:
        self.write_full_config()
        session = self.start_run("parked-review-trial", 71_000)
        self.start_numbered_phase(session, "A", 71_010)
        _ = self.run_findings(
            session, "open", "--severity", "minor", "--title", "phase A finding",
            "--caught-by", "worker", "--lens", "contract", at=71_020,
        )
        self.start_slot_pass(session, "review", "review", 71_030)
        self.finish_slot_pass(session, "review", "completed", 71_510)
        self.team_slot = ""
        self.start_numbered_phase(session, "B", 71_520)
        self.assertEqual(self.open_phase_ids(session), ["A", "B"])
        self.assertEqual(
            self.run_command("review-trial", "--session-dir", str(session), "--phase-id", "A", at=71_530),
            "review trial: ux 0 findings, code 1 findings, review-worker minutes 8, "
            + "ux check minutes 0, ux repair minutes 0",
        )

    def test_the_review_writer_preserves_caller_counts_and_phase_identity(self) -> None:
        self.write_full_config()
        session = self.start_run("shared-review-writer", 71_200)
        self.start_phase(session, 71_210)
        state = self.read_state(session)
        phase = recorder_state.open_phases(state)[0]
        metadata = {"unit": "unit Ω", "phase": phase["id"], "phase_instance_id": phase["instance_id"],
                    "history_file": state["history_file"]}
        with patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.history_dir)}):
            for number, lens, status, raised in ((1, "contract", "reviewed", 3), (2, "", "error", 7),
                                                (1, "ux", "void", 2), (1, "contract", "reviewed", 0)):
                progress_history.write_review_turn(session, metadata, reviewer="reviewer Ω", thread_id="thread",
                                                   lens=lens, pass_number=number, started_at=71_220,
                                                   status=status, raised=raised,
                                                   details={"pool": "pool", "lease_ordinal": 0, "prime_hash": ""})
        records = [cast(dict[str, object], json.loads(path.read_text()))
                   for path in (self.history_dir / "review_turns" / session.name).glob("*.json")]
        self.assertCountEqual([record["raised"] for record in records], [3, 7, 2, 0])
        self.assertCountEqual([record["kind"] for record in records], ["broad", "closure", "ux", "broad"])
        self.assertCountEqual([record["status"] for record in records], ["reviewed", "error", "void", "reviewed"])
        self.assertTrue(all(record["phase_instance_id"] == phase["instance_id"] for record in records))
        self.assertTrue(all(record["unit"] == "unit Ω" and record["reviewer"] == "reviewer Ω" for record in records))
        self.assertTrue(all(record["pool"] == "pool" and record["lease_ordinal"] == 0 and record["prime_hash"] == ""
                            for record in records))
        self.assertTrue(all(record["pass"] == 2 for record in records if record["kind"] == "closure"))
        self.assertTrue(all(cast(float, record["finished_at"]) >= cast(int, record["started_at"]) for record in records))
        self.assertIn("code 0 findings", self.run_command("review-trial", "--session-dir", str(session), at=71_300))
        self.assertIn("1 completed review with 3 numbered points", self.last_recorder_stderr)
        _ = self.run_command("finish-phase", "--session-dir", str(session), "--status", "completed", at=71_310)
        _ = self.run_command("start-phase", "--session-dir", str(session), "--phase-id", "next", "--phase-title", "Next", at=71_320)
        self.assertIn("code 0 findings", self.run_command("review-trial", "--session-dir", str(session), at=71_330))

        self.assertEqual(self.last_recorder_stderr, "")

    def test_review_trial_ignores_numbered_answers_in_a_passing_closure(self) -> None:
        self.write_full_config()
        session = self.start_run("closure-answers", 71_500)
        self.start_phase(session, 71_510)
        _ = self.run_findings(
            session, "open", "--severity", "minor", "--title", "one ledger finding",
            "--caught-by", "worker", "--lens", "contract", at=71_520,
        )
        state = self.read_state(session)
        phase = recorder_state.open_phases(state)[0]
        metadata = {"phase": phase["id"], "phase_instance_id": phase["instance_id"]}
        reply = self.root / "closure.txt"
        _ = reply.write_text("1. The repair is correct.\n2. The tests pass.\n3. No findings remain.\n")
        with patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.history_dir)}):
            progress_history.write_review_turn(
                session, metadata, reviewer="contract", thread_id="thread", lens="contract",
                pass_number=2, started_at=71_530, status="reviewed", raised=3,
                details={"output": str(reply)},
            )
        self.assertIn("code 1 findings", self.run_command(
            "review-trial", "--session-dir", str(session), at=71_600,
        ))

        self.assertEqual(self.last_recorder_stderr, "")
        with patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.history_dir)}):
            for start in (71_525, 71_540):
                progress_history.write_review_turn(
                    session, metadata, reviewer="contract", thread_id="thread", lens="contract",
                    pass_number=2, started_at=start, status="reviewed", raised=4, details={},
                )
        _ = (self.history_dir / "review_turns" / session.name / "partial.json").write_text("{")
        trial = ("review-trial", "--session-dir", str(session), "--started")
        for cutoff, count, points in ((71_530, 2, 7), (71_541, 0, 0)):
            with self.subTest(cutoff=cutoff):
                start_time = datetime.fromtimestamp(cutoff, UTC).isoformat()
                self.assertIn("code 0 findings", self.run_command(*trial, start_time, at=71_600))
                if count:
                    self.assertEqual(len(self.last_recorder_stderr.splitlines()), 1)
                    self.assertIn(f"{count} completed reviews with {points} numbered points", self.last_recorder_stderr)
                    self.assertIn("findings.py open --phase 3 ...", self.last_recorder_stderr)
                else:
                    self.assertEqual(self.last_recorder_stderr, "")
        ledger = session / "findings_state.json"
        saved = cast(dict[str, dict[str, dict[str, object]]], json.loads(ledger.read_text()))
        del saved["findings"]["F001"]["opened_at"]
        _ = ledger.write_text(json.dumps(saved))
        self.assertIn("code 1 findings", self.run_command(*trial, "1970-01-01T19:52:10Z", at=71_600))
        self.assertEqual(self.last_recorder_stderr, "")

    def test_review_trial_counts_ledger_entries_without_opening_events(self) -> None:
        self.write_full_config()
        session = self.start_run("missing-opening-events", 71_500)
        self.start_phase(session, 71_510)
        for lens in ("ux", "contract", "ux,craft"):
            _ = self.run_findings(
                session, "open", "--severity", "minor", "--title", f"finding from {lens}",
                "--caught-by", "worker", "--lens", lens, at=71_520,
            )
        history = Path(cast(str, self.read_state(session)["history_file"]))
        events = self.read_events("missing-opening-events")
        _ = history.write_text("".join(json.dumps(event) + "\n" for event in events
                                      if event.get("event_type") != "finding_opened"))
        expected = "review trial: ux 2 findings, code 2 findings"
        self.assertIn(expected, self.run_command(
            "review-trial", "--session-dir", str(session), at=71_530,
        ))
        _ = self.run_command("finish-phase", "--session-dir", str(session),
                             "--status", "completed", at=71_540)
        _ = self.run_command("start-phase", "--session-dir", str(session),
                             "--phase-id", "4", "--phase-title", "Next phase", at=71_550)
        _ = self.run_findings(
            session, "open", "--severity", "minor", "--title", "a different ledger",
            "--caught-by", "worker", "--lens", "contract", at=71_560,
        )
        self.assertIn(expected, self.run_command(
            "review-trial", "--session-dir", str(session), "--phase-id", "3", at=71_570,
        ))
        self.assertIn("ux 0 findings, code 1 findings", self.run_command(
            "review-trial", "--session-dir", str(session), at=71_580,
        ))

    def test_review_trial_keeps_a_routed_and_closed_finding(self) -> None:
        self.write_full_config()
        session = self.start_run("routed-trial", 71_500)
        self.start_phase(session, 71_510)
        finding = self.run_findings(
            session, "open", "--severity", "minor", "--title", "follow-up work",
            "--caught-by", "worker", "--lens", "contract", at=71_520,
        )
        _ = self.run_findings(
            session, "route", "--id", finding, "--reason", "spec-gap",
            "--owner", "follow-up", "--work-order", "Repair the missing case",
            "--due", "next phase", at=71_530,
        )
        self.assertIn("code 1 findings", self.run_command(
            "review-trial", "--session-dir", str(session), at=71_540,
        ))
        state = self.read_state(session)
        instance = recorder_state.open_phases(state)[0]["instance_id"]
        run_id = Path(cast(str, state["history_file"])).stem
        _ = self.run_command("finish-phase", "--session-dir", str(session),
                             "--status", "completed", at=71_550)
        _ = self.run_command("start-phase", "--session-dir", str(session),
                             "--phase-id", "4", "--phase-title", "Receive routed work", at=71_560)
        _ = self.run_findings(
            session, "close-route", "--from", f"{run_id}:{instance}:{finding}",
            "--evidence", "The receiving phase repaired the missing case", at=71_570,
        )
        self.assertIn("code 1 findings", self.run_command(
            "review-trial", "--session-dir", str(session), "--phase-id", "3", at=71_580,
        ))

    def test_review_trial_counts_each_code_finding_once(self) -> None:
        self.write_full_config()
        started_at = 71_000
        session_dir = self.start_run("code-findings", started_at)
        self.start_phase(session_dir, started_at + 10)

        def assert_trial_counts(ux_findings: int, code_findings: int, at: int) -> None:
            self.assertEqual(
                self.run_command(
                    "review-trial", "--session-dir", str(session_dir), at=at
                ),
                f"review trial: ux {ux_findings} findings, code {code_findings} findings, "
                + "review-worker minutes 0, ux check minutes 0, ux repair minutes 0",
            )

        for index, lens in enumerate(("adversary,contract", "contract", "contract")):
            _ = self.run_findings(
                session_dir,
                "open",
                "--severity",
                "minor",
                "--title",
                f"code finding {index}",
                "--caught-by",
                "delegate",
                "--lens",
                lens,
                at=started_at + 20 + index,
            )
        _ = self.run_findings(
            session_dir,
            "open",
            "--severity",
            "minor",
            "--title",
            "unit director finding",
            "--caught-by",
            "delegate",
            at=started_at + 30,
        )
        assert_trial_counts(0, 4, started_at + 40)

        for offset, lens, ux_findings, code_findings in (
            (50, "ux", 1, 4),
            (51, "ux,craft", 2, 5),
            (52, "both", 2, 6),
        ):
            _ = self.run_findings(
                session_dir,
                "open",
                "--severity",
                "minor",
                "--title",
                f"finding from {lens}",
                "--caught-by",
                "delegate",
                "--lens",
                lens,
                at=started_at + offset,
            )
            assert_trial_counts(ux_findings, code_findings, started_at + offset + 1)

        history = Path(cast(str, self.read_state(session_dir)["history_file"]))
        opened = next(event for event in self.read_events("code-findings")
                      if event.get("event_type") == "finding_opened")
        with history.open("a", encoding="utf-8") as stream:
            _ = stream.write(json.dumps(opened) + "\n")
        assert_trial_counts(2, 6, started_at + 60)

    def test_review_trial_uses_the_ledger_despite_review_totals(self) -> None:
        """Review totals do not replace the findings in the ledger."""
        self.write_full_config()
        started_at = 71_500
        session_dir = self.start_run("raised-findings", started_at)
        self.start_phase(session_dir, started_at + 10)
        state = cast(dict[str, object], json.loads(
            (session_dir / "progress_history_state.json").read_text(encoding="utf-8")))
        instance_id = cast(str, recorder_state.open_phases(state)[0]["instance_id"])
        _ = self.run_findings(
            session_dir, "open", "--severity", "minor", "--title", "opened by the director",
            "--caught-by", "worker", "--lens", "contract", at=started_at + 20,
        )

        def trial() -> str:
            return self.run_command("review-trial", "--session-dir", str(session_dir), at=started_at + 40)

        # The ledger count stays the same when review records arrive.
        self.assertIn("code 1 findings", trial())
        records = self.history_dir / "review_turns" / session_dir.name
        records.mkdir(parents=True)
        for name, instance, kind, status, raised in (
            ("adversary", instance_id, "broad", "reviewed", 3),
            ("contract", instance_id, "broad", "reviewed", 2),
            ("closure", instance_id, "closure", "reviewed", 1),
            ("failed", instance_id, "broad", "error", 7),
            ("ux", instance_id, "ux", "reviewed", 4),
            ("other-phase", "another-instance", "broad", "reviewed", 9),
        ):
            _ = (records / f"{name}.json").write_text(json.dumps({
                "phase_instance_id": instance, "kind": kind, "status": status, "raised": raised,
            }), encoding="utf-8")
        _ = (records / "torn.json").write_text("{", encoding="utf-8")
        self.assertEqual(
            trial(),
            "review trial: ux 0 findings, code 1 findings, review-worker minutes 0, "
            + "ux check minutes 0, ux repair minutes 0",
        )

    def test_a_recorded_zero_review_does_not_erase_ledger_findings(self) -> None:
        self.write_full_config()
        started_at = 71_600
        session = self.start_run("zero-review-evidence", started_at)
        self.start_phase(session, started_at + 10)
        state = cast(dict[str, object], json.loads((session / "progress_history_state.json").read_text()))
        instance = str(recorder_state.open_phases(state)[0]["instance_id"])
        _ = self.run_findings(session, "open", "--severity", "minor", "--title", "director finding",
                              "--caught-by", "worker", "--lens", "contract", at=started_at + 20)
        self.assertIn("code 1 findings", self.run_command("review-trial", "--session-dir", str(session), at=started_at + 30))
        records = self.history_dir / "review_turns" / session.name
        records.mkdir(parents=True)
        _ = (records / "71620-123-0.json").write_text(json.dumps({
            "phase_instance_id": instance, "arm": "own", "kind": "broad", "status": "reviewed", "raised": 0,
        }))
        self.assertIn("code 1 findings", self.run_command("review-trial", "--session-dir", str(session), at=started_at + 40))

    def test_pool_and_own_review_records_add_no_findings_without_a_ledger(self) -> None:
        self.write_full_config()
        started_at = 71_700
        session = self.start_run("mixed-review-evidence", started_at)
        self.start_phase(session, started_at + 10)
        state = cast(dict[str, object], json.loads((session / "progress_history_state.json").read_text()))
        instance = recorder_state.open_phases(state)[0]["instance_id"]
        records = self.history_dir / "review_turns" / session.name
        records.mkdir(parents=True)
        for sequence, arm, raised in ((0, "pool", 2), (1, "own", 3), (2, "own", 0)):
            _ = (records / f"71720-123-{sequence}.json").write_text(json.dumps({
                "phase_instance_id": instance, "arm": arm, "kind": "broad", "status": "reviewed", "raised": raised,
            }))
        self.assertIn("code 0 findings", self.run_command("review-trial", "--session-dir", str(session), at=started_at + 40))

    def test_review_trial_reports_the_screenshot_check_and_its_repair_minutes(self) -> None:
        """The check's own minutes, and only the fix rounds that covered a ux finding."""
        self.write_full_config()
        base = 72_000
        session_dir = self.start_run("uxcost", base)
        self.start_phase(session_dir, base + 10)
        _ = self.run_command(
            "start-activity", "--session-dir", str(session_dir),
            "--label", "UX review", "--activity", "judging the shots", at=base + 100,
        )
        _ = self.run_command("finish-activity", "--session-dir", str(session_dir), at=base + 250)

        def repair(finding: str, lens: str, round_number: int, workers: tuple[tuple[str, int], ...], at: int) -> None:
            _ = self.run_findings(
                session_dir, "open", "--severity", "blocker", "--title", f"{lens} finding",
                "--file", "src/lib.rs", "--caught-by", "worker", "--lens", lens, at=at,
            )
            _ = self.run_findings(session_dir, "gate", at=at + 5)
            _ = self.run_findings(session_dir, "dispatch", "--covers", finding, at=at + 10)
            for slot, _ in workers:
                self.start_slot_pass(session_dir, slot, "fix", at + 20, fix_pass=round_number)
            for slot, elapsed in workers:
                self.finish_slot_pass(session_dir, slot, "completed", at + 20 + elapsed)
            self.team_slot = ""
            _ = self.run_findings(session_dir, "landed", at=at + 2_000)
            _ = self.run_findings(
                session_dir, "verdict", "--id", finding, "--state", "accepted",
                "--evidence", "repaired", at=at + 2_010,
            )

        # Round 1 repairs a code finding: none of its 600 s is the check's.
        repair("F001", "adversary", 1, (("impl", 600),), base + 300)
        # Round 2 repairs a ux finding on two workers: 900 + 300 s is 20 minutes.
        repair("F002", "ux", 2, (("impl", 900), ("test", 300)), base + 3_000)

        # Ledger rounds preserve the repair join when dispatch events are missing.
        history = Path(cast(str, self.read_state(session_dir)["history_file"]))
        _ = history.write_text("".join(json.dumps(event) + "\n" for event in self.read_events("uxcost")
                                      if event.get("event_type") != "finding_batch_dispatched"))
        # 150 s rounds to 3 minutes, not 2.
        self.assertEqual(
            self.run_command("review-trial", "--session-dir", str(session_dir), at=base + 6_000),
            "review trial: ux 1 findings, code 1 findings, review-worker minutes 3, "
            + "ux check minutes 3, ux repair minutes 20",
        )

        for offset, ux, repair_minutes in ((3_000, 1, 20), (3_001, 0, 0)):
            with self.subTest(offset=offset):
                start = datetime.fromtimestamp(base + offset, UTC).isoformat()
                self.assertEqual(
                    self.run_command("review-trial", "--session-dir", str(session_dir), "--started", start, at=base + 6_000),
                    f"review trial: ux {ux} findings, code 0 findings, review-worker minutes 0, "
                    + f"ux check minutes 0, ux repair minutes {repair_minutes}",
                )

    def test_review_trial_counts_a_back_dated_subagent_review_as_review_worker_minutes(self) -> None:
        """A subagent review recorded after it returns adds its own minutes, and none to the ux check."""
        self.write_full_config()
        base = 73_000
        session_dir = self.start_run("subagent-review", base)
        self.start_phase(session_dir, base + 10)

        def moment(offset: int) -> str:
            return datetime.fromtimestamp(base + offset, UTC).isoformat()

        _ = self.run_command(
            "start-activity", "--session-dir", str(session_dir), "--label", "Subagent review",
            "--activity", "reviewing the diff", "--started-at", moment(100), at=base + 2_000,
        )
        _ = self.run_command(
            "finish-activity", "--session-dir", str(session_dir), "--finished-at", moment(1_300), "--result", "clean",
            at=base + 2_010,
        )
        started = self.phase_events("subagent-review", "activity_started")[-1]
        finished = self.phase_events("subagent-review", "activity_finished")[-1]
        self.assertEqual((started.get("timestamp_epoch"), started.get("backfilled")), (float(base + 100), True))
        self.assertEqual((finished.get("timestamp_epoch"), finished.get("activity_elapsed_seconds")),
                         (float(base + 1_300), 1_200))
        self.assertEqual(
            self.run_command("review-trial", "--session-dir", str(session_dir), at=base + 2_100),
            "review trial: ux 0 findings, code 0 findings, review-worker minutes 20, "
            + "ux check minutes 0, ux repair minutes 0",
        )

        for offset, minutes in ((100, 20), (101, 0)):
            with self.subTest(offset=offset):
                self.assertIn(f"review-worker minutes {minutes},", self.run_command(
                    "review-trial", "--session-dir", str(session_dir), "--started", moment(offset), at=base + 2_100,
                ))

    def record_subagent_review(self, session: Path, start: float, end: int, result: str,
                               activity: str = "reviewing the diff", status: str = "completed",
                               label: str = "Subagent review") -> None:
        def moment(at: float) -> str:
            return datetime.fromtimestamp(at, UTC).isoformat()

        _ = self.run_command("start-activity", "--session-dir", str(session), "--label", label,
                             "--activity", activity, "--started-at", moment(start), at=end)
        _ = self.run_command("finish-activity", "--session-dir", str(session), "--finished-at", moment(end),
                             "--result", result, "--status", status, at=end)

    def open_subagent_finding(self, session: Path, at: int, *extra: str) -> None:
        _ = self.run_findings(session, "open", "--severity", "minor", "--title", "review finding",
                              "--caught-by", "worker", *extra, at=at)

    def test_review_trial_adds_the_findings_named_by_subagent_reviews(self) -> None:
        self.write_full_config()
        base = 75_000
        session = self.start_run("subagent-counts", base)
        self.start_phase(session, base + 10)
        self.record_subagent_review(session, base + 100, base + 160, "1 medium, 5 low")
        self.record_subagent_review(session, base + 200, base + 260, "approve, 2 nits")
        trial = ("review-trial", "--session-dir", str(session))
        self.assertEqual(self.run_command(*trial, at=base + 300),
                         "review trial: ux 0 findings, code 8 findings, review-worker minutes 2, "
                         + "ux check minutes 0, ux repair minutes 0")
        self.assertEqual(self.last_recorder_stderr, "")
        start = datetime.fromtimestamp(base + 101, UTC).isoformat()
        self.assertIn("code 2 findings, review-worker minutes 1,", self.run_command(*trial, "--started", start, at=base + 300))
        # This finding comes from the review before the window, so the second review still adds its own.
        self.open_subagent_finding(session, base + 210)
        self.assertIn("code 3 findings, review-worker minutes 1,", self.run_command(*trial, "--started", start, at=base + 300))

    def test_review_trial_counts_a_subagent_review_in_the_ledger_once(self) -> None:
        self.write_full_config()
        base = 76_000
        session = self.start_run("subagent-ledger", base)
        self.start_phase(session, base + 10)
        # The first two reviews ran at the same time, so they share the ledger entries.
        self.record_subagent_review(session, base + 100, base + 200, "2 minor")
        self.record_subagent_review(session, base + 110, base + 210, "wrong test expectations")
        self.open_subagent_finding(session, base + 220)
        self.open_subagent_finding(session, base + 310)
        trial = ("review-trial", "--session-dir", str(session))
        self.assertIn("code 2 findings,", self.run_command(*trial, at=base + 320))
        # The second finding opened while this review ran, but it comes from the reviews that had ended.
        self.record_subagent_review(session, base + 300, base + 400, "all closed, 3 low")
        self.assertIn("code 5 findings,", self.run_command(*trial, at=base + 410))
        # A UX finding or the unit director's own finding does not record the review.
        self.open_subagent_finding(session, base + 415, "--lens", "ux")
        _ = self.run_findings(session, "open", "--severity", "minor", "--title", "director finding",
                              "--caught-by", "main", at=base + 420)
        self.assertIn("code 6 findings,", self.run_command(*trial, at=base + 430))
        self.open_subagent_finding(session, base + 440)
        self.assertIn("code 4 findings,", self.run_command(*trial, at=base + 450))
        self.assertEqual(self.last_recorder_stderr, "")

    def test_review_trial_reports_an_unreadable_subagent_review_until_its_findings_are_entered(self) -> None:
        self.write_full_config()
        base = 77_000
        session = self.start_run("subagent-unknown", base)
        self.start_phase(session, base + 10)
        self.record_subagent_review(session, base + 100, base + 160, "approve with fixes", "adversary lens")
        self.record_subagent_review(session, base + 200, base + 260, "2 minor")
        trial = ("review-trial", "--session-dir", str(session))
        self.assertEqual(self.run_command(*trial, at=base + 300),
                         "review trial: ux 0 findings, code unknown findings, review-worker minutes 2, "
                         + "ux check minutes 0, ux repair minutes 0")
        warning, known = self.last_recorder_stderr.splitlines()
        self.assertEqual(known, "The readable part has 2 code findings.")
        for words in ('"adversary lens"', "Jan 01, 1970, 21:25 UTC", '"approve with fixes"', "findings.py open --phase 3"):
            self.assertIn(words, warning)
        # An entry with the printed detail opens after the next review and still belongs to the first one.
        detail = warning.split('--detail "')[1].split('"')[0]
        self.open_subagent_finding(session, base + 310, "--detail", detail)
        self.assertIn("code 3 findings,", self.run_command(*trial, at=base + 320))
        self.assertEqual(self.last_recorder_stderr, "")

    def test_review_trial_needs_the_result_of_each_subagent_review(self) -> None:
        self.write_full_config()
        base = 78_000
        for status, code in (("interrupted", "unknown"), ("error", "unknown"), ("open", "unknown"), ("canceled", "2")):
            with self.subTest(status=status):
                session = self.start_run(f"subagent-{status}", base)
                self.start_phase(session, base + 10)
                self.record_subagent_review(session, base + 100, base + 160, "2 minor")
                if status == "open":
                    _ = self.run_command("start-activity", "--session-dir", str(session), "--label", "Subagent review",
                                         "--activity", "contract lens", at=base + 200)
                else:
                    self.record_subagent_review(session, base + 200, base + 800, "", "contract lens", status)
                trial = ("review-trial", "--session-dir", str(session))
                self.assertIn(f"code {code} findings, review-worker minutes 1,", self.run_command(*trial, at=base + 900))
                if status == "canceled":
                    self.assertEqual(self.last_recorder_stderr, "")
                else:
                    warning, known = self.last_recorder_stderr.splitlines()
                    self.assertEqual(known, "The readable part has 2 code findings.")
                    for words in ('"contract lens"', "Jan 01, 1970, 21:43 UTC", "findings.py open --phase 3", "record the review again"):
                        self.assertIn(words, warning)
                # A review without a result is not the source of a finding, so the finding belongs to the completed review.
                self.open_subagent_finding(session, base + 910)
                _ = self.run_command(*trial, at=base + 920)
                self.assertEqual(self.last_recorder_stderr.splitlines()[1:],
                                 [] if status == "canceled" else ["The readable part has 1 code finding."])

    def test_review_trial_settles_a_subagent_review_without_a_result(self) -> None:
        self.write_full_config()
        base = 80_000
        for way in ("recorded again", "run again", "finding entered"):
            with self.subTest(way=way):
                session = self.start_run(f"subagent-{way.replace(' ', '-')}", base)
                self.start_phase(session, base + 10)
                # An earlier review with the same text and a later review with a different text settle nothing.
                self.record_subagent_review(session, base + 100, base + 160, "clean", "adversary lens")
                self.record_subagent_review(session, base + 200.5, base + 800, "", "adversary lens", "interrupted")
                self.record_subagent_review(session, base + 810, base + 870, "clean", "contract lens")
                trial = ("review-trial", "--session-dir", str(session))
                self.assertIn("code unknown findings, review-worker minutes 2,", self.run_command(*trial, at=base + 900))
                warning = self.last_recorder_stderr
                detail = warning.split('--detail "')[1].split('"')[0]
                printed_start = datetime.fromisoformat(warning.split("--started-at ")[1].split()[0]).timestamp()
                self.assertEqual(printed_start, base + 200.5)
                self.assertIn("with --phase-id 3, the same activity text", warning)
                window = datetime.fromtimestamp(base + 201, UTC).isoformat()
                self.assertIn("code 0 findings, review-worker minutes 1,",
                              self.run_command(*trial, "--started", window, at=base + 900))
                self.assertEqual(self.last_recorder_stderr, "")
                if way == "finding entered":
                    self.open_subagent_finding(session, base + 910, "--detail", detail)
                else:
                    # A start some seconds before the live record also settles the review.
                    start = base + 195 if way == "recorded again" else base + 910
                    self.record_subagent_review(session, start, start + 60, "1 minor", "adversary lens")
                minutes = 2 if way == "finding entered" else 3
                self.assertIn(f"code 1 findings, review-worker minutes {minutes},", self.run_command(*trial, at=base + 1_000))
                self.assertEqual(self.last_recorder_stderr, "")

    def test_review_trial_adds_the_findings_named_by_ux_reviews(self) -> None:
        self.write_full_config()
        base = 79_000
        session = self.start_run("ux-counts", base)
        self.start_phase(session, base + 10)

        def review(start: int, result: str, status: str = "completed") -> None:
            self.record_subagent_review(session, base + start, base + start + 60, result, "judging the shots", status, "UX review")

        def trial(at: int) -> str:
            return self.run_command("review-trial", "--session-dir", str(session), at=base + at)

        review(100, "5 defects, moved to Phase 31")
        review(200, "", "interrupted")
        self.assertEqual(trial(300), "review trial: ux 5 findings, code 0 findings, review-worker minutes 2, "
                         + "ux check minutes 2, ux repair minutes 0")
        self.assertEqual(self.last_recorder_stderr, "")
        review(210, "pass")
        self.assertIn("ux 5 findings,", trial(300))
        review(300, "1 defect, not this phase")
        self.assertIn("ux unknown findings, code 0 findings,", trial(400))
        warning, known = self.last_recorder_stderr.splitlines()
        self.assertIn("--caught-by worker --lens ux", warning)
        self.assertEqual(known, "The readable part has 5 UX findings.")
        # The second review that names findings can repeat the rows of the first one.
        review(400, "1 defect")
        self.assertIn("ux unknown findings, code 0 findings,", trial(500))
        warning, = self.last_recorder_stderr.splitlines()
        self.assertIn("can repeat the same rows", warning)
        self.assertEqual(warning.count("--caught-by worker --lens ux"), 1)
        # One UX finding in the ledger settles each UX review of the phase.
        self.open_subagent_finding(session, base + 510, "--lens", "ux")
        self.assertIn("ux 1 findings, code 0 findings,", trial(520))
        self.assertEqual(self.last_recorder_stderr, "")

    def test_a_finding_comes_from_the_last_ended_review_and_its_overlaps(self) -> None:
        def outside(spans: dict[str, tuple[int, int]], *found: tuple[int, str]) -> str:
            reviews = [subagent_reviews.CompletedReview(name.lower() * 8, name, start, "", end)
                       for name, (start, end) in spans.items()]
            findings = [{"caught_by": "worker", "opened_at": at, "detail": detail} for at, detail in found]
            return "".join(review.activity for review in subagent_reviews.outside_ledger(reviews, findings))

        apart = {"A": (100, 200), "D": (300, 400)}
        overlapping = {"A": (100, 200), "B": (110, 210), "C": (205, 300)}
        for spans, opened, expected in (
            (apart, 90, "AD"), (apart, 150, "D"), (apart, 200, "D"), (apart, 310, "D"), (apart, 410, "A"),
            (overlapping, 215, "C"), (overlapping, 310, "A"),
        ):
            with self.subTest(spans=spans, opened=opened):
                self.assertEqual(outside(spans, (opened, "")), expected)
        both = "subagent review aaaaaaaa and subagent review dddddddd"
        self.assertEqual(outside(apart, (410, both)), "")
        self.assertEqual(outside(apart, (410, "subagent review aaaaaaaa")), "D")

    def test_named_findings_reads_only_clear_results(self) -> None:
        unreadable = subagent_reviews.NoReadableCount()
        cases: tuple[tuple[str, int | subagent_reviews.NoReadableCount], ...] = (
            ("1 medium, 5 low", 6), ("2 blockers, 5 minor, 1 nit", 8), ("0 blockers, 4 minor, 3 nits", 7),
            ("5 findings", 5), ("2 P1, 2 P2, 3 P3", 7), ("1 medium and 1 low finding", 2), ("4 minor", 4),
            ("one minor", 1), ("2 medium and 2 low findings", 4), ("5 findings: 2 medium, 3 low", 5),
            ("approve with fixes: 1 minor, 3 nits", 4), ("approve, 2 nits", 2), ("no blocker, 2 minor", 2),
            ("7 closed, 2 new minor", 2), ("all closed, 2 new nits", 2),
            ("six points closed; 1 minor and 2 nits new", 3), ("all closed", 0),
            ("all 8 points closed; no new finding", 0), ("1 high, 1 medium (rare), 3 small", 5),
            ("2 minor, both accepted", 2), ("3 low, all repaired", 3), ("Approve. 2 Nits.", 2),
            ("2 medium, 2 low faults", 4), ("one new defect", 1), ("6 style findings", 6), ("0 blocking, 1 low point", 1),
            ("ready; two low points accepted", 2), ("2 nits accepted", 2), ("accepted, 9 closed, 2 minor open", 2),
            ("2 medium closed; 1 new low", 1), ("1 low stays, 2 nits", 2),
            ("closed, 1 new minor", 1), ("6 closed, 1 new minor", 1), ("5 accepted, 2 new nits", 2),
            ("4 of 4 accepted; 1 nit", 1), ("8 findings closed; 1 new finding", 1),
            ("5 closed, 3 new: 1 medium, 2 low", 3), ("reject: 1 blocker, 5 minor", 6), ("changes: 1 minor, 2 nits", 3),
            ("1 minor, 4 nits; style pass", 5), ("2 findings repaired, 1 new nit", 1), ("4 defects", 4), ("5 defects, moved to Phase 31", 5),
            ("4 defects, all moved", 4), ("4 defects, routed", 4),
            *((text, 0) for text in ("0 findings: 0 medium, 0 low", "no findings, no blockers", "0 blockers, 0 minor", "style pass")),
            *((text, 0) for text in ("closed", "fixed", "all fixed", "both fixed, no new finding", "4 of 4 fixed", "approve, 4 of 4 closed")),
            *((text, 0) for text in ("clean", "pass", "approve", "approved", "accepted", "ready", "no findings", "0 open")),
            *((text, unreadable) for text in (
                "", "approve with fixes", "request changes", "low findings only, repaired",
                "wrong test expectations and missing cause tests",
                "4 of 5 closed; 1 new medium and 2 low; code can be smaller",
                "no blocker", "7 closed", "5 accepted", "2 repaired", "3 of 4 fixed", "all repaired", "5 findings: 2 medium", "approve with fixes, no findings",
                "approve (with fixes)", "1 minor (and two nits)", "5", "1 low stays", "2 medium closed",
                "2 findings, 2 findings", "3 findings; 1 medium, 2 low", "1 medium, 2 low: 3 findings", "5 findings: 2 medium, 4 low",
                "approve, 2 findings repaired", "approve, 2 findings accepted", "5 low; 3 low repaired",
                "changes requested", "rejected", "changes: 0 blockers, 0 minor", "all moved", "1 defect, not this phase")),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(subagent_reviews.named_findings(text), expected)

    def test_a_back_dated_activity_time_out_of_bounds_is_refused(self) -> None:
        """Each refusal leaves the open activity active and records no finish."""
        base = 74_000
        session_dir = self.start_run("bad-activity-time", base)
        self.start_phase(session_dir, base + 100)

        def moment(offset: int) -> str:
            return datetime.fromtimestamp(base + offset, UTC).isoformat()

        def assert_refused(result: subprocess.CompletedProcess[str], cause: str, label: str, finishes: int) -> None:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(cause, result.stderr)
            phase = recorder_state.open_phases(self.read_state(session_dir))[-1]
            activity = cast(dict[str, object], phase["activity"])
            self.assertEqual((activity["label"], activity["status"]), (label, "active"))
            self.assertEqual(len(self.phase_events("bad-activity-time", "activity_finished")), finishes)

        def start(offset: int) -> subprocess.CompletedProcess[str]:
            return self.run_failing_command(
                "start-activity", "--session-dir", str(session_dir), "--label", "Subagent review",
                "--activity", "reviewing", "--started-at", moment(offset), at=base + 400,
            )

        def finish(offset: int) -> subprocess.CompletedProcess[str]:
            return self.run_failing_command(
                "finish-activity", "--session-dir", str(session_dir), "--finished-at", moment(offset),
                at=base + 410,
            )

        _ = self.run_command(
            "start-activity", "--session-dir", str(session_dir), "--label", "Verify",
            "--activity", "verifying", at=base + 150,
        )
        assert_refused(start(500), f"--started-at {moment(500)} is in the future", "Verify", 0)
        assert_refused(start(50), "--started-at is before Phase 3 started", "Verify", 0)
        # The accepted start interrupts Verify: one finish event.
        self.assertEqual(start(200).returncode, 0)
        assert_refused(finish(180), "--finished-at is before the activity 'Subagent review' started",
                       "Subagent review", 1)
        assert_refused(finish(600), f"--finished-at {moment(600)} is in the future", "Subagent review", 1)

    def test_a_back_dated_activity_start_interrupts_the_active_one_at_that_time(self) -> None:
        base = 75_000
        session_dir = self.start_run("back-dated-interrupt", base)
        self.start_phase(session_dir, base + 10)
        _ = self.run_command(
            "start-activity", "--session-dir", str(session_dir), "--label", "Verify",
            "--activity", "verifying", at=base + 50,
        )
        _ = self.run_command(
            "start-activity", "--session-dir", str(session_dir), "--label", "Subagent review",
            "--activity", "reviewing", "--started-at",
            datetime.fromtimestamp(base + 100, UTC).isoformat(), at=base + 900,
        )
        closed = self.phase_events("back-dated-interrupt", "activity_finished")[-1]
        self.assertEqual(
            (closed.get("activity_label"), closed.get("status"), closed.get("timestamp_epoch"),
             closed.get("activity_elapsed_seconds"), closed.get("backfilled")),
            ("Verify", "interrupted", float(base + 100), 50, True),
        )

    def test_a_back_dated_start_before_the_active_activity_closes_it_at_now(self) -> None:
        base = 75_500
        session_dir = self.start_run("back-dated-before-active", base)
        self.start_phase(session_dir, base + 10)
        _ = self.run_command(
            "start-activity", "--session-dir", str(session_dir), "--label", "Verify",
            "--activity", "verifying", at=base + 500,
        )
        _ = self.run_command(
            "start-activity", "--session-dir", str(session_dir), "--label", "Subagent review",
            "--activity", "reviewing", "--started-at",
            datetime.fromtimestamp(base + 100, UTC).isoformat(), at=base + 900,
        )
        closed = self.phase_events("back-dated-before-active", "activity_finished")[-1]
        self.assertEqual(
            (closed.get("activity_label"), closed.get("status"), closed.get("timestamp_epoch"),
             closed.get("activity_elapsed_seconds"), closed.get("backfilled")),
            ("Verify", "interrupted", float(base + 900), 400, None),
        )

    def test_the_board_refuses_a_handoff_that_names_no_role(self) -> None:
        """A handoff is a role change; prose there is a movement the table never shows."""
        session_dir = self.start_run("barehandoff", 65_000)
        environment = os.environ.copy()
        environment["UNIT_NOW_EPOCH"] = "65001"
        refused = subprocess.run(
            ["bash", str(BOARD), "post", str(session_dir), "test", "handoff", "round 8 done"],
            capture_output=True,
            text=True,
            env=environment,
            check=False,
        )
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("board.sh role", refused.stderr)
        log = session_dir / "board.log"
        self.assertNotIn("handoff", log.read_text(encoding="utf-8") if log.exists() else "")
        # The verb writes the field the table reads, and is the way through.
        self.run_board(session_dir, "role", "test", "review", "converging", at=65_002)
        self.assertIn("[test] handoff: role=review converging", log.read_text(encoding="utf-8"))

    def test_a_round_falls_back_when_no_board_exists(self) -> None:
        """A phase whose team has not registered still renders a row."""
        self.write_full_config()
        started_at = 60_000
        session_dir = self.start_run("noboard", started_at)
        _ = self.run_command(
            "start-phase",
            "--session-dir",
            str(session_dir),
            "--phase-id",
            "2",
            "--phase-title",
            "Nothing posted",
            at=started_at,
        )
        _ = self.run_command(
            "start-pass",
            "--session-dir",
            str(session_dir),
            "--pass-kind",
            "impl",
            "--fix-pass",
            "0",
            "--activity",
            "working",
            "--called-task",
            "direct.implementation",
            "--called-family",
            "codex",
            "--called-model",
            "gpt-called",
            "--called-effort",
            "high",
            at=started_at + 10,
        )
        header = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "10",
            "--project-percent",
            "10",
            "--phase-raw-percent",
            "10",
            "--phase-percent",
            "10",
            "--cap-stage",
            "implementation",
            "--activity",
            "working",
            at=started_at + 200,
        )
        rows = self.table_rows(
            header,
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        # No board and no worker on the pass: the window sits in no round, so it
        # renders on its own the way every solo run always has, drawn in the
        # worker its kind names.
        self.assertEqual(
            [rows[0][0], *rows[0][3:5]], ["Impl", "impl 3m running", "-"]
        )

    def test_a_run_of_verifications_counts_as_one_stage(self) -> None:
        """Consecutive windows sharing a label spend one of the table's slots."""
        self.write_full_config()
        started_at = 61_000
        session_dir = self.start_run("verifications", started_at)
        _ = self.run_command(
            "start-phase",
            "--session-dir",
            str(session_dir),
            "--phase-id",
            "9",
            "--phase-title",
            "Retry budget",
            at=started_at,
        )
        self.run_pass(
            session_dir,
            "impl",
            0,
            "writing the retry budget",
            started_at + 10,
            started_at + 200,
        )
        # A repair round triggers verification more than once -- a failure, a
        # rerun, the scoped test that follows it -- and they land within a
        # minute of each other.
        for index in range(3):
            _ = self.run_command(
                "start-activity",
                "--session-dir",
                str(session_dir),
                "--label",
                "Verification",
                "--activity",
                "test hana_clerestory",
                at=started_at + 220 + index * 40,
            )
            _ = self.run_command(
                "finish-activity",
                "--session-dir",
                str(session_dir),
                "--status",
                "completed",
                "--result",
                "pass",
                at=started_at + 240 + index * 40,
            )
        _ = self.run_command(
            "start-pass",
            "--session-dir",
            str(session_dir),
            "--pass-kind",
            "fix",
            "--fix-pass",
            "1",
            "--activity",
            "repairing the budget",
            "--called-task",
            "direct.implementation",
            "--called-family",
            "codex",
            "--called-model",
            "gpt-called",
            "--called-effort",
            "high",
            at=started_at + 400,
        )
        header = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "40",
            "--project-percent",
            "40",
            "--phase-raw-percent",
            "60",
            "--phase-percent",
            "60",
            "--cap-stage",
            "implementation",
            "--activity",
            "repairing the budget",
            at=started_at + 440,
        )
        rows = self.table_rows(
            header,
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        # Three stages, three rows: the verification run is one stage of the
        # cap AND one row of the table, its gate-by-gate story in the notes
        # beneath. Counting its windows singly once dropped the implementation
        # the phase opened with; rendering them singly filled the table with
        # rows a reader could tell apart only by result.
        self.assertEqual(
            [row[0] for row in rows],
            ["Impl", "Verification", "Fix 1"],
        )
        self.assertNotIn("Earlier:", header)

    def test_the_stage_table_names_every_window_the_phase_opened(self) -> None:
        """Each pass and activity in start order, with what the ledger recorded."""
        self.write_full_config()
        started_at = 60_000
        session_dir = self.start_run("stages", started_at)
        _ = self.run_command(
            "start-phase",
            "--session-dir",
            str(session_dir),
            "--phase-id",
            "7",
            "--phase-title",
            "Drift records",
            at=started_at,
        )
        self.run_pass(
            session_dir,
            "impl",
            0,
            "writing the drift records",
            started_at + 10,
            started_at + 200,
        )
        self.run_pass(
            session_dir,
            "review",
            0,
            "independent review of the finished code",
            started_at + 220,
            started_at + 300,
        )
        for index in (1, 2):
            _ = self.run_findings(
                session_dir,
                "open",
                "--severity",
                "blocker",
                "--title",
                f"finding {index}",
                "--file",
                "src/lib.rs",
                "--line",
                str(index),
                "--caught-by",
                "both",
                at=started_at + 320,
            )
        _ = self.run_findings(session_dir, "gate", at=started_at + 325)
        _ = self.run_findings(session_dir, "dispatch", "--covers", "F001,F002", at=started_at + 330)
        self.run_pass(
            session_dir,
            "fix",
            1,
            "repairing both findings",
            started_at + 340,
            started_at + 500,
        )
        _ = self.run_findings(session_dir, "landed", at=started_at + 500)
        self.run_pass(
            session_dir,
            "review",
            0,
            "closure review of the repair",
            started_at + 520,
            started_at + 560,
        )
        for finding in ("F001", "F002"):
            _ = self.run_findings(
                session_dir,
                "verdict",
                "--id",
                finding,
                "--state",
                "accepted",
                "--evidence",
                "repaired",
                at=started_at + 580,
            )
        _ = self.run_command(
            "start-activity",
            "--session-dir",
            str(session_dir),
            "--label",
            "Verification",
            "--activity",
            "test hana_clerestory",
            at=started_at + 600,
        )
        _ = self.run_command(
            "finish-activity",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            "--result",
            "pass",
            at=started_at + 640,
        )
        _ = self.run_command(
            "start-pass",
            "--session-dir",
            str(session_dir),
            "--pass-kind",
            "review",
            "--activity",
            "checking the remaining plan against what shipped",
            "--called-task",
            "direct.review",
            "--called-family",
            "codex",
            "--called-model",
            "gpt-called",
            "--called-effort",
            "max",
            at=started_at + 660,
        )
        header = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "50",
            "--project-percent",
            "50",
            "--phase-raw-percent",
            "95",
            "--phase-percent",
            "95",
            "--cap-stage",
            "closure",
            "--activity",
            "checking the remaining plan against what shipped",
            at=started_at + 700,
        )
        rows = self.table_rows(
            header,
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        # A solo run records no worker, so every window keeps a row and the
        # per-window finding attribution it always had -- for the last three
        # stages, which is all the table draws. The three before them are named
        # by the line above it rather than dropped without a word.
        self.assertEqual(
            [(row[0], row[2], row[5]) for row in rows],
            [
                ("Review Fix 1", "40s", "2 fixed"),
                ("Verification", "40s", "pass"),
                ("Review 3", "40s", "running"),
            ],
        )
        self.assertIn("*Earlier: 3 stages not shown - Impl through Fix 1.*", header)
        # A slotless pass is drawn in the worker its kind names -- the closure
        # review under Agent 2, the worker that reviews, where a reader looks for
        # it -- and a unit-director activity names no worker and keeps both dashes.
        self.assertEqual(
            [tuple(row[3:5]) for row in rows],
            [
                ("-", "review 40s done"),
                ("-", "-"),
                ("-", "review 40s running"),
            ],
        )
        self.assertIn("▸ **Review 3 - checking the remaining plan against what shipped**", header)
        # Which agent ran each window is the `timeline` view's question, and the
        # unit director ran verification itself, so that row has no worker there.
        stage_rows = self.table_rows(
            self.run_command(
                "timeline",
                "--session-dir",
                str(session_dir),
                at=started_at + 700,
            ),
            ["Stage", "Main", "Worker", "Start", "Elapsed", "Result"],
        )
        self.assertEqual((stage_rows[4][1], stage_rows[4][2]), ("gpt-main xhigh", ""))
        self.assertEqual(stage_rows[0][1], "gpt-main xhigh")

    def write_models_registry(self) -> None:
        """A registry under the temporary home, so arm-review resolves the same
        agent review.sh would without reading this machine's real assignments."""
        _ = write_registry(self.models_config_file, {
            "roles": {"worker.implement": "codex:gpt-called:xhigh", "worker.review": "codex:gpt-blind:max"},
            "codex.agents": {"gpt-called": "low,medium,high,xhigh,max", "gpt-blind": "low,medium,high,xhigh,max"},
        })

    def arm_early_review(self, session_dir: Path, at: int) -> str:
        return self.run_command(
            "arm-review",
            "--session-dir",
            str(session_dir),
            "--activity",
            "reviewing the diff the writer is still producing",
            at=at,
        )

    def test_an_early_review_naming_its_phase_watches_that_phase_directory(self) -> None:
        """`review.sh --phase` writes its status there, so the marker must watch the same file."""
        self.write_models_registry()
        started_at = 90_000
        session_dir = self.start_run("early-phase", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        _ = self.run_command(
            "arm-review", "--session-dir", str(session_dir), "--phase-id", "3", "--lens", "adversary", "--worker", "review7",
            "--activity", "reviewing the diff the writer is still producing", at=started_at + 100,
        )
        state = cast(dict[str, object], json.loads((session_dir / "progress_history_state.json").read_text()))
        armed = cast(dict[str, object], recorder_state.open_phases(state)[0]["early_review"])
        self.assertEqual(armed["called_task"], "worker.review")
        self.assertEqual(armed["status_file"], str(session_dir / "phases" / "3" / "review7_status_adversary"))
        self.assertEqual(armed["pid_file"], str(session_dir / "phases" / "3" / "review7_pid_adversary"))

    def test_an_early_review_runs_as_its_own_row_beside_the_open_pass(self) -> None:
        """The one moment two agents work at once, shown as two running rows."""
        self.write_models_registry()
        started_at = 90_000
        session_dir = self.start_run("early", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        _ = self.arm_early_review(session_dir, started_at + 100)
        header = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "40",
            "--project-percent",
            "40",
            "--phase-raw-percent",
            "75",
            "--phase-percent",
            "75",
            "--cap-stage",
            "implementation",
            "--activity",
            "correcting retry recovery",
            at=started_at + 160,
        )
        rows = self.table_rows(
            header,
            ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
        )
        # Neither window has opened a round -- the writer predates workers and the
        # armed reviewer has no pass yet -- so there is no round for the
        # reviewer to join and it keeps the row beside the writer that it
        # always had.
        self.assertEqual(
            [(row[0], row[2], row[5]) for row in rows],
            [("Fix 2", "2m", "running"), ("Review Fix 2", "1m", "running (early)")],
        )
        # The armed reviewer claims the test worker, where the adversary lens sits
        # and a lone closure reviewer reads, so it is drawn under Agent 2.
        self.assertEqual(
            [tuple(row[3:5]) for row in rows],
            [("fix 2m running", "-"), ("-", "review 1m running")],
        )
        # The report is about the writer, so the sentence beneath the table names
        # it -- not the reviewer, whose row is now the last one.
        self.assertIn("▸ **Fix 2 - correcting retry recovery**", header)

    def test_the_early_reviewers_real_pass_supersedes_its_armed_row(self) -> None:
        self.write_models_registry()
        started_at = 91_000
        session_dir = self.start_run("adopted", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        pass_id = self.arm_early_review(session_dir, started_at + 100)
        _ = self.run_command(
            "finish-pass",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=started_at + 200,
        )
        _ = self.run_command(
            "start-pass",
            "--session-dir",
            str(session_dir),
            "--pass-kind",
            "review",
            "--activity",
            "reviewing the finished diff",
            "--called-task",
            "direct.review",
            "--called-family",
            "codex",
            "--called-model",
            "gpt-blind",
            "--early-review-pass-id",
            pass_id,
            "--called-effort",
            "max",
            at=started_at + 210,
        )
        rendered = self.run_command(
            "timeline",
            "--session-dir",
            str(session_dir),
            at=started_at + 240,
        )
        stage_rows = self.table_rows(
            rendered,
            ["Stage", "Main", "Worker", "Start", "Elapsed", "Result"],
        )
        self.assertEqual(
            [(row[0], row[5]) for row in stage_rows],
            [("Fix 2", "done"), ("Review Fix 2", "running")],
        )
        disarmed = [
            event
            for event in self.read_events("adopted")
            if event.get("event_type") == "early_review_disarmed"
        ]
        self.assertEqual([event["reason"] for event in disarmed], ["adopted"])

    def test_history_counts_the_adopted_early_review_in_its_pass(self) -> None:
        self.write_models_registry()
        base = 91_000
        session = self.start_run("adopted-history", base)
        self.start_phase_and_pass(session, base)
        pass_id = self.arm_early_review(session, base + 100)
        arguments = ("--session-dir", str(session))
        _ = self.run_command("finish-pass", *arguments, "--status", "completed", at=base + 110)
        _ = self.run_command("start-pass", *arguments, "--pass-kind", "review", "--activity", "Review the diff",
                             "--called-task", "direct.review", "--called-family", "codex",
                             "--called-model", "gpt-blind", "--early-review-pass-id", pass_id, at=base + 120)
        _ = self.run_command("finish-pass", *arguments, "--status", "completed", at=base + 130)
        disarmed, = self.phase_events(session.name, "early_review_disarmed")
        review, = [event for event in self.phase_events(session.name, "pass_finished") if event["pass_kind"] == "review"]
        self.assertEqual(disarmed.get("pass_instance_id"), review["pass_instance_id"])

        argv = ["history", "stages", "--stage", "review", "--format", "json"]
        output = io.StringIO()
        with (patch.dict(os.environ, {"SKILL_HISTORY_STATE_ROOT": str(self.history_dir.parent)}),
              patch.object(sys, "argv", argv), redirect_stdout(output)):
            stage_history.main()
        report = cast(dict[str, dict[str, object]], json.loads(output.getvalue()))
        self.assertEqual(report["_meta"]["agent_seconds"], 30)

    def test_only_the_reserved_review_pass_adopts_its_early_work(self) -> None:
        self.write_models_registry()
        base = 91_000
        session = self.start_run("reserved-early-review", base)
        self.start_phase_and_pass(session, base)
        pass_id = self.arm_early_review(session, base + 100)
        arguments = ("--session-dir", str(session))
        _ = self.run_command("finish-pass", *arguments, "--status", "completed", at=base + 110)
        review = (*arguments, "--pass-kind", "review", "--activity", "Review the diff",
                  "--called-task", "direct.review", "--called-family", "codex", "--called-model", "gpt-blind")
        other_id = self.run_command("start-pass", *review, "--print-pass-id", at=base + 120)
        self.assertNotEqual(other_id, pass_id)
        self.assertEqual(self.phase_events(session.name, "early_review_disarmed"), [])
        refused = self.run_failing_command("start-pass", *review, "--early-review-pass-id", other_id, at=base + 125)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("no early review reserved for this pass", refused.stderr)
        self.assertEqual(self.phase_events(session.name, "early_review_disarmed"), [])

        _ = self.run_command("finish-pass", *arguments, "--status", "completed", at=base + 130)
        adopted = self.run_command("start-pass", *review, "--early-review-pass-id", pass_id,
                                   "--print-pass-id", at=base + 140)
        self.assertEqual(adopted, pass_id)
        event, = self.phase_events(session.name, "early_review_disarmed")
        self.assertEqual((event["pass_instance_id"], event["early_review_elapsed_seconds"]), (pass_id, 40))

    def test_a_killed_early_reviewer_leaves_no_row_behind(self) -> None:
        """A marker outliving its launcher would show a phantom agent working."""
        self.write_models_registry()
        started_at = 92_000
        session_dir = self.start_run("orphan", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        _ = self.arm_early_review(session_dir, started_at + 100)
        dead = subprocess.Popen(["true"])
        _ = dead.wait()
        pid_file = session_dir / "review_pid"
        _ = pid_file.write_text(f"{dead.pid}\n", encoding="utf-8")
        os.utime(pid_file, (started_at + 110, started_at + 110))
        rendered = self.run_command(
            "timeline",
            "--session-dir",
            str(session_dir),
            at=started_at + 160,
        )
        stage_rows = self.table_rows(
            rendered,
            ["Stage", "Main", "Worker", "Start", "Elapsed", "Result"],
        )
        self.assertEqual([row[0] for row in stage_rows], ["Fix 2"])

    def test_a_reviewer_that_failed_before_delivery_leaves_no_row_behind(self) -> None:
        """review.sh's own status retires the row a killed launcher cannot."""
        self.write_models_registry()
        started_at = 94_000
        session_dir = self.start_run("failed-early", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        status = session_dir / "review_status"
        # The status a previous pass left behind must not retire the new row.
        _ = status.write_text("reviewed\n", encoding="utf-8")
        os.utime(status, (started_at + 50, started_at + 50))
        _ = self.arm_early_review(session_dir, started_at + 100)
        armed = self.run_command(
            "timeline",
            "--session-dir",
            str(session_dir),
            at=started_at + 120,
        )
        self.assertIn("running (early)", armed)

        _ = status.write_text("error\n", encoding="utf-8")
        os.utime(status, (started_at + 130, started_at + 130))
        retired = self.run_command(
            "timeline",
            "--session-dir",
            str(session_dir),
            at=started_at + 140,
        )
        self.assertNotIn("running (early)", retired)

    def test_arming_an_early_review_without_an_open_pass_is_refused(self) -> None:
        started_at = 93_000
        session_dir = self.start_run("unpaired", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        _ = self.run_command(
            "finish-pass",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=started_at + 60,
        )
        failure = self.run_failing_command(
            "arm-review",
            "--session-dir",
            str(session_dir),
            "--activity",
            "reviewing nothing in particular",
            at=started_at + 70,
        )
        self.assertNotEqual(failure.returncode, 0)
        self.assertIn("a pass must be open", failure.stderr)
        self.assertIn("launch it through assign.sh", failure.stderr)

    def test_an_activity_records_its_own_identity_not_the_finished_pass(self) -> None:
        """A finished pass stays in state; it used to stamp every later event."""
        started_at = 70_000
        session_dir = self.start_run("identity", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        _ = self.run_command(
            "finish-pass",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=started_at + 60,
        )
        _ = self.run_command(
            "start-activity",
            "--session-dir",
            str(session_dir),
            "--label",
            "Style",
            "--activity",
            "style-only review of the phase diff",
            at=started_at + 70,
        )
        started = [
            event
            for event in self.read_events("identity")
            if event.get("event_type") == "activity_started"
        ]
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0]["activity_label"], "Style")
        self.assertEqual(started[0]["activity_text"], "style-only review of the phase diff")
        self.assertNotIn("pass_kind", started[0])
        self.assertNotIn("called_agent", started[0])

    def test_the_timeline_reports_a_phase_the_run_has_already_finished(self) -> None:
        started_at = 80_000
        session_dir = self.start_run("recorded", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        _ = self.run_command(
            "finish-pass",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=started_at + 100,
        )
        _ = self.run_command(
            "finish-phase",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            at=started_at + 120,
        )
        rendered = self.run_command(
            "timeline",
            "--session-dir",
            str(session_dir),
            at=started_at + 900,
        )
        self.assertIn("**Phase 3: Retry handling - elapsed 00:02:00 - completed**", rendered)
        self.assertIn(
            "| Fix 2 | gpt-main xhigh | gpt-called high | 22:13:30 | 00:01:30 | done",
            rendered,
        )

        missing = self.run_failing_command(
            "timeline",
            "--session-dir",
            str(session_dir),
            "--phase",
            "9",
            at=started_at + 900,
        )
        self.assertEqual(missing.returncode, 1)
        self.assertIn("recorded no phase 9", missing.stderr)

    def write_claude_transcript(self, session_id: str, model: str, effort: str) -> None:
        transcript = self.root / ".claude" / "projects" / "demo" / f"{session_id}.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        _ = transcript.write_text(
            json.dumps({"type": "assistant", "message": {"model": model}, "effort": effort}) + "\n",
            encoding="utf-8",
        )

    def write_codex_transcript(self, thread_id: str, model: str, effort: str) -> None:
        transcript = self.root / ".codex" / "sessions" / f"rollout-{thread_id}.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        _ = transcript.write_text(
            json.dumps({"type": "turn_context", "payload": {"model": model, "effort": effort}}) + "\n",
            encoding="utf-8",
        )

    def open_pass_and_activity(
        self,
        session_dir: Path,
        started_at: int,
        claude_session: str,
        codex_session: str = "",
    ) -> list[dict[str, object]]:
        """Open a phase, then a pass and an activity as the given session.

        Returns the stored `main_agent` after the pass and after the activity.
        """
        _ = self.run_command(
            "start-phase",
            "--session-dir",
            str(session_dir),
            "--phase-id",
            "3",
            "--phase-title",
            "Retry handling",
            at=started_at,
        )
        _ = self.run_command(
            "start-pass",
            "--session-dir",
            str(session_dir),
            "--pass-kind",
            "impl",
            "--activity",
            "writing the retry path",
            "--called-task",
            "direct.implementation",
            "--called-family",
            "codex",
            "--called-model",
            "gpt-called",
            "--called-effort",
            "high",
            at=started_at + 10,
            claude_session=claude_session,
            codex_session=codex_session,
        )
        read = cast(Callable[[Path], dict[str, object]], vars(pass_recorder)["read_state"])
        after_pass = cast("dict[str, object]", read(session_dir)["main_agent"])
        _ = self.run_command(
            "start-activity",
            "--session-dir",
            str(session_dir),
            "--label",
            "Style",
            "--activity",
            "style-only review of the phase diff",
            at=started_at + 20,
            claude_session=claude_session,
            codex_session=codex_session,
        )
        after_activity = cast("dict[str, object]", read(session_dir)["main_agent"])
        return [after_pass, after_activity]

    def test_a_window_picks_up_the_main_agent_changing_mid_run(self) -> None:
        """`start-run` detects the unit director once, and it can change after."""
        started_at = 90_000
        session_dir = self.start_run("switched", started_at)
        self.write_claude_transcript("main-switched", "sonnet-5", "low")
        for identity in self.open_pass_and_activity(session_dir, started_at, "main-switched"):
            self.assertEqual(
                (identity["model"], identity["effort"], identity["session_id"]),
                ("sonnet-5", "low", "main-switched"),
            )
        rendered = self.run_command(
            "timeline",
            "--session-dir",
            str(session_dir),
            at=started_at + 100,
        )
        self.assertIn("| sonnet-5 low |", rendered)
        self.assertNotIn("gpt-main xhigh", rendered)

    def test_a_window_opened_in_a_codex_worker_keeps_the_director(self) -> None:
        """A Codex worker inherits the director's Claude session but has its own thread."""
        started_at = 91_000
        session_dir = self.start_run("codexworker", started_at)
        self.write_claude_transcript("main-codexworker", "sonnet-5", "low")
        self.write_codex_transcript("worker-thread", "gpt-worker", "medium")
        director = cast("dict[str, object]", self.read_state(session_dir)["main_agent"])
        for identity in self.open_pass_and_activity(
            session_dir, started_at, "main-codexworker", codex_session="worker-thread"
        ):
            self.assertEqual(identity, director)

    def test_a_window_opened_by_a_claude_worker_keeps_the_director(self) -> None:
        """A Claude worker is a Claude Code session of its own."""
        started_at = 92_000
        session_dir = self.start_run("claudeworker", started_at)
        self.write_claude_transcript("claude-worker", "sonnet-5", "low")
        director = cast("dict[str, object]", self.read_state(session_dir)["main_agent"])
        for identity in self.open_pass_and_activity(session_dir, started_at, "claude-worker"):
            self.assertEqual(identity, director)

    def test_the_directors_window_repairs_a_main_agent_a_worker_overwrote(self) -> None:
        """The staff parent identifies the director after a worker overwrites the run history."""
        started_at = 93_000
        session_dir = self.start_run("repaired", started_at)
        state = self.read_state(session_dir)
        state["main_agent"] = {
            "family": "codex", "model": "gpt-worker", "effort": "medium", "session_id": "worker-thread"}
        _ = (session_dir / "progress_history_state.json").write_text(json.dumps(state), encoding="utf-8")
        native = fixture_runtime_id("main-repaired")
        owner = fixture_member("showrunner", name="repair-owner")
        unit = fixture_member("unit", name="repair", parent=owner.id, runtime_id=native)
        state["owner_staff_id"] = unit.id
        _ = (session_dir / "progress_history_state.json").write_text(json.dumps(state), encoding="utf-8")
        self.write_claude_transcript(native, "sonnet-5", "low")
        for identity in self.open_pass_and_activity(session_dir, started_at, native):
            self.assertEqual(
                (identity["model"], identity["effort"], identity["session_id"]),
                ("sonnet-5", "low", native),
            )

    def test_identity_detection_prefers_codex_falls_back_to_claude_and_refuses_unknown(self) -> None:
        codex = self.root / ".codex/sessions/turn-codex-session.jsonl"
        claude = self.root / ".claude/projects/project/claude-session.jsonl"
        codex.parent.mkdir(parents=True)
        claude.parent.mkdir(parents=True)
        _ = codex.write_text(json.dumps({"type": "turn_context", "payload": {"model": "codex-model"}}) + "\n")
        _ = claude.write_text(json.dumps({"type": "assistant", "message": {"model": "claude-model"}}) + "\n")
        plan = self.working_dir / "identity-plan.md"
        _ = plan.write_text("## Delegation Context\n\n- **Project:** Identity fallback\n")
        environment = os.environ.copy()
        self.isolate_recorder_roots(environment)
        self.isolate_identity(environment)
        environment.update({"CODEX_THREAD_ID": "codex-session", "CLAUDE_CODE_SESSION_ID": "claude-session",
                            "UNIT_HISTORY_DIR": str(self.history_dir), "UNIT_NOW_EPOCH": "1000"})
        for family, model in (("codex", "codex-model"), ("claude", "claude-model"), ("unknown", "unknown")):
            with self.subTest(family=family):
                session = self.root / f"identity-{family}"
                result = invoke_recorder(["start-run", "--session-dir", str(session),
                                          "--working-dir", str(self.working_dir), "--plan-doc", str(plan)],
                                         environment, self.working_dir)
                if family == "unknown":
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("Unable to detect the unit director's model and effort", result.stderr)
                    self.assertFalse((session / "progress_history_state.json").exists())
                else:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    identity = cast("dict[str, object]", self.read_state(session)["main_agent"])
                    self.assertEqual((identity["family"], identity["model"], identity["effort"]),
                                     (family, model, "unset"))
                if family == "codex":
                    _ = codex.write_text('{"type":"turn_context","payload":{}}\n')
                elif family == "claude":
                    claude.unlink()

    def test_the_eta_names_the_day_the_work_is_expected_to_land(self) -> None:
        """A duration has to be added to the clock by hand; an arrival does not."""
        session_dir = self.start_run("arrival", 0)
        _ = self.run_command(
            "start-phase",
            "--session-dir",
            str(session_dir),
            "--phase-id",
            "3",
            "--phase-title",
            "Retry handling",
            at=70_000,
        )
        _ = self.run_command(
            "start-pass",
            "--session-dir",
            str(session_dir),
            "--pass-kind",
            "impl",
            "--activity",
            "writing the retry path",
            "--called-task",
            "direct.implementation",
            "--called-family",
            "codex",
            "--called-model",
            "gpt-called",
            "--called-effort",
            "high",
            at=70_010,
        )
        header = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "10",
            "--project-percent",
            "10",
            "--phase-raw-percent",
            "50",
            "--phase-percent",
            "50",
            "--cap-stage",
            "implementation",
            "--activity",
            "writing the retry path",
            at=80_000,
        )
        phase_row = next(line for line in header.splitlines() if line.startswith("| Phase 3"))
        self.assertEqual(
            [cell.strip() for cell in phase_row.strip("|").split("|")][1:4],
            ["50", "02:46:40", "tomorrow 01:00"],
        )


    def test_the_eta_band_brackets_the_arrival_and_names_its_own_swing(self) -> None:
        """One arrival hides how firm it is; two bracket it and show the spread.

        Ten points of doubt either way produce an asymmetric phase band, and
        the parenthesised distances show its spread without clock arithmetic.
        """
        session_dir = self.start_run("band", 0)
        self.start_phase_and_pass(session_dir, 70_000)
        header = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "10",
            "--project-percent",
            "10",
            "--phase-raw-percent",
            "50",
            "--phase-percent",
            "50",
            "--cap-stage",
            "implementation",
            "--activity",
            "writing the retry path",
            at=80_000,
        )
        phase_row = next(line for line in header.splitlines() if line.startswith("| Phase 3"))
        self.assertEqual(
            [cell.strip() for cell in phase_row.strip("|").split("|")][5:],
            ["tomorrow 00:04 (-00:55)", "tomorrow 02:23 (+01:23)"],
        )


    def test_the_header_names_no_position_when_ids_and_order_disagree(self) -> None:
        """A deferred earlier phase and a retired id leave three numbers apart.

        Phase 3 is in flight, one of four phases is done, and the active
        heading is the second. The header names where the run is and no
        position; the Phase row names the id and the Phases column the count.
        """
        session_dir = self.start_run("position", 0)
        plan_path = self.working_dir / "docs" / "position.md"
        _ = plan_path.write_text(
            plan_path.read_text(encoding="utf-8")
            + "### Phase 1 — Deferred  · status: todo\n\n"
            + "### Phase 3 — Live work  · status: todo\n\n"
            + "### Phase 4 — Shrunk archive form (`bbac234`)\n\n"
            + "### Phase 5 — Waiting  · status: todo\n\n",
            encoding="utf-8",
        )
        self.start_phase_and_pass(session_dir, 70_000)
        header = self.run_command(
            "progress", "--tables",
            "--session-dir",
            str(session_dir),
            "--project-raw-percent",
            "90",
            "--project-percent",
            "90",
            "--phase-raw-percent",
            "50",
            "--phase-percent",
            "50",
            "--cap-stage",
            "implementation",
            "--activity",
            "writing the retry path",
            at=80_000,
        )
        self.assertEqual(
            header.splitlines()[0],
            "**bevy_hana_rubric - feature/rubric**",
        )
        # The supplied 90 is advisory; one finished phase and a half-done
        # second of four is 38.
        self.assertIn("| Project |  38 | ", header)
        self.assertIn("| 1 of 4 done |", header)
        self.assertIn("| Phase 3 |", header)

    def test_the_phases_count_adds_a_run_phase_the_plan_has_no_heading_for(self) -> None:
        """Phase 3 opened before its plan listed phases, and the plan lists 1 and 2.

        The count takes Phase 3 in, so the report never puts "Phase 3" beside
        "of 2" (hana cables, 2026-10-19: "19 of 31 done" beside "Phase 32").
        """
        session_dir = self.start_run("unlisted", 0)
        self.start_phase_and_pass(session_dir, 70_000)
        plan_path = self.working_dir / "docs" / "unlisted.md"
        _ = plan_path.write_text(
            plan_path.read_text(encoding="utf-8")
            + "### Phase 1 — Done work  · status: done\n\n"
            + "### Phase 2 — Waiting  · status: todo\n\n",
            encoding="utf-8",
        )
        header = self.run_progress(session_dir, 80_000)
        self.assertIn("| 1 of 3 done |", header)
        self.assertIn("| Phase 3 |", header)

    def test_start_phase_refuses_a_phase_the_plan_has_no_heading_for(self) -> None:
        session_dir = self.start_run("refused", 0)
        plan_path = self.working_dir / "docs" / "refused.md"
        _ = plan_path.write_text(
            plan_path.read_text(encoding="utf-8") + "### Phase 1 — Only phase  · status: todo\n\n",
            encoding="utf-8",
        )
        result = self.run_failing_command(
            "start-phase", "--session-dir", str(session_dir), "--phase-id", "3",
            "--phase-title", "Retry handling", at=70_000,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Phase 3 has no heading in", result.stderr)
        state = cast(dict[str, object], json.loads(
            (session_dir / "progress_history_state.json").read_text(encoding="utf-8")
        ))
        self.assertEqual(state["phase"], {})

        _ = self.run_command(
            "start-phase", "--session-dir", str(session_dir), "--phase-id", "final",
            "--phase-title", "Final gate", at=70_000,
        )
        phase = recorder_state.open_phases(self.read_state(session_dir))[-1]
        self.assertEqual(phase["id"], "final")

    def test_start_phase_names_a_run_plan_with_no_phase_heading(self) -> None:
        session_dir = self.start_run("no-headings", 0)
        _ = self.run_command(
            "start-phase", "--session-dir", str(session_dir), "--phase-id", "1",
            "--phase-title", "First phase", at=70_000,
        )
        self.assertEqual(self.last_recorder_stderr, self.no_heading_note("no-headings", "1"))
        self.assertEqual([phase["id"] for phase in recorder_state.open_phases(self.read_state(session_dir))], ["1"])

    def test_start_phase_and_progress_report_unknown_plan_statuses(self) -> None:
        session_dir = self.start_run("plan-status", 0)
        plan = self.working_dir / "docs" / "plan-status.md"
        _ = plan.write_text(
            plan.read_text(encoding="utf-8")
            + "\n### Phase 5p — Waiting for input\n**Status:** paused yesterday\n"
            + "\n### Phase 5p2: Continue the work\n**Status:** open\n",
            encoding="utf-8",
        )
        missing = self.run_failing_command("start-phase", "--session-dir", str(session_dir), "--phase-id", "5p12",
                                           "--phase-title", "Missing phase", at=70_000)
        self.assertIn("Phase 5p12 has no heading in", missing.stderr)
        start = ("start-phase", "--session-dir", str(session_dir), "--phase-id", "5p2",
                 "--phase-title", "Continue the work")
        _ = self.run_command(*start, at=70_000)
        warning = "plan: phase 5p has an unknown status word 'paused'; read as not finished"
        self.assertEqual(self.last_recorder_stderr.splitlines(), [warning])
        active = recorder_state.open_phases(self.read_state(session_dir))
        _ = self.run_command(*start, at=70_010)
        self.assertEqual(self.last_recorder_stderr.splitlines(), [warning])
        self.assertEqual(recorder_state.open_phases(self.read_state(session_dir)), active)
        report = self.run_progress(session_dir, 70_100)
        self.assertIn("| 0 of 2 done |", report)
        self.assertEqual(self.last_recorder_stderr.splitlines(), [warning])

    def test_start_phase_accepts_a_plan_in_the_phase_worktree(self) -> None:
        session_dir = self.start_run("phase-worktree-plan", 0)
        home_plan = self.working_dir / "docs" / "phase-worktree-plan.md"
        home_text = (home_plan.read_text(encoding="utf-8")
                     + "\n## Phases\n\n### Phase 1 — First phase  · status: todo\n\n")
        _ = home_plan.write_text(home_text, encoding="utf-8")
        checkout = self.root / "phase-8"
        git = ["git", "-C", str(self.working_dir)]
        _ = subprocess.run([*git, "commit", "--allow-empty", "-qm", "Base"],
                           capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        _ = subprocess.run([*git, "worktree", "add", "--detach", str(checkout), "HEAD"],
                           capture_output=True, check=True, timeout=TEST_HANG_GUARD_SECS)
        plan_argument = home_plan.relative_to(self.working_dir)
        phase_plan = checkout / plan_argument
        phase_plan.parent.mkdir()
        _ = phase_plan.write_text(home_text + "### Phase 8 — New phase  · status: todo\n\n", encoding="utf-8")

        start = ("start-phase", "--session-dir", str(session_dir), "--phase-id", "8", "--phase-title", "New phase")
        before = self.read_state(session_dir)
        with chdir(checkout):
            result = self.run_failing_command(*start, at=70_000)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(f"Phase 8 has no heading in {home_plan}", result.stderr)
            self.assertEqual(self.read_state(session_dir), before)
            _ = self.run_command(*start, "--plan-doc", str(plan_argument), at=70_000)

        state = self.read_state(session_dir)
        self.assertEqual([phase["id"] for phase in recorder_state.open_phases(state)], ["8"])
        self.assertEqual(state["plan_doc"], before["plan_doc"])

    def test_start_phase_refuses_a_missing_explicit_plan(self) -> None:
        session_dir = self.start_run("missing-phase-plan", 0)
        home_plan = self.working_dir / "docs" / "missing-phase-plan.md"
        _ = home_plan.write_text(home_plan.read_text(encoding="utf-8")
                                 + "\n## Phases\n\n### Phase 8 — New phase  · status: todo\n\n", encoding="utf-8")
        missing_plan = self.root / "missing.md"
        before = self.read_state(session_dir)
        result = self.run_failing_command(
            "start-phase", "--session-dir", str(session_dir), "--phase-id", "8", "--phase-title", "New phase",
            "--plan-doc", str(missing_plan), at=70_000,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(result.stderr.splitlines()), 1)
        self.assertIn(f"--plan-doc: cannot read plan file {missing_plan}", result.stderr)
        self.assertEqual(self.read_state(session_dir), before)

    def test_start_phase_accepts_a_standing_ticket_id_outside_the_numbered_plan(self) -> None:
        session_dir = self.start_run("standing", 0)
        plan_path = self.working_dir / "docs" / "standing.md"
        # style_plan.py next-phase writes the ticket id as the title, not the number.
        _ = plan_path.write_text(
            plan_path.read_text(encoding="utf-8") + "### Phase 201 — types-unit-201  · status: todo\n\n",
            encoding="utf-8",
        )
        _ = self.run_command(
            "start-phase", "--session-dir", str(session_dir), "--phase-id", "types-unit-201",
            "--phase-title", "types-unit-201", at=70_000,
        )
        state = cast(dict[str, object], json.loads(
            (session_dir / "progress_history_state.json").read_text(encoding="utf-8")
        ))
        phase = recorder_state.open_phases(state)[0]
        self.assertEqual(phase["id"], "types-unit-201")
        self.assertIn("| 0 of 1 done |", self.run_progress(session_dir, 80_000))

    def report_eta_chain(self, name: str, *, ranged: bool = True) -> tuple[Path, str]:
        def at(hour: int, minute: int) -> int:
            return int(datetime(2026, 10, 16, hour, minute, tzinfo=UTC).timestamp())

        session_dir = self.start_run(name, at(16, 0), unit_owned=True)
        plan_path = self.working_dir / "docs" / f"{name}.md"
        lines = [
            "### Phase 4 — Finished delivery  · status: done", "",
            "### Phase 5 — Current delivery  · status: todo", "",
            "### Phase 6 — Next delivery  · status: todo", "",
        ]
        lines += ["### Phase 7 — Last delivery  · status: todo", ""]
        _ = plan_path.write_text(
            plan_path.read_text(encoding="utf-8") + "\n".join(lines), encoding="utf-8",
        )
        _ = self.run_command(
            "start-phase", "--session-dir", str(session_dir),
            "--phase-id", "4", "--phase-title", "Finished delivery", at=at(16, 18),
        )
        _ = self.run_command(
            "finish-phase", "--session-dir", str(session_dir), "--status", "completed",
            at=at(16, 28),
        )
        _ = self.run_command(
            "start-phase", "--session-dir", str(session_dir),
            "--phase-id", "5", "--phase-title", "Current delivery", at=at(16, 30),
        )
        _ = self.run_command(
            "start-pass", "--session-dir", str(session_dir), "--pass-kind", "impl",
            "--activity", "building the delivery", "--called-task", "direct.implementation",
            "--called-family", "codex", "--called-model", "fixture-model", at=at(16, 30),
        )
        _ = self.run_command(
            "eta", "--session-dir", str(session_dir), "--time", "18:30",
            *(("--earliest", "18:20", "--latest", "18:50") if ranged else ()), "--basis", "stated",
            at=at(17, 40),
        )
        report = self.run_command(
            "progress", "--tables", "--session-dir", str(session_dir),
            "--project-raw-percent", "10", "--project-percent", "10",
            "--phase-raw-percent", "50", "--phase-percent", "50",
            "--cap-stage", "implementation", "--activity", "building the delivery",
            at=at(18, 0),
        )
        return session_dir, report

    @staticmethod
    def report_time(hour: int, minute: int = 0) -> int:
        return int(datetime(2026, 10, 16, hour, minute, tzinfo=UTC).timestamp())

    def short_report_fixture(
        self, name: str, *, promises: tuple[str, ...] = ("17:15", "17:45", "18:30"),
        running_fix: bool = True, completed_fix: bool = True,
    ) -> Path:
        session_dir = self.start_run(name, self.report_time(15))
        plan = self.working_dir / "docs" / f"{name}.md"
        _ = plan.write_text(
            plan.read_text(encoding="utf-8") + "\n".join((
                "### Phase 3 — Retry handling  · status: todo", "",
                "### Phase 4 — Next delivery  · status: todo", "",
            )), encoding="utf-8",
        )
        self.start_phase(session_dir, self.report_time(15))
        if completed_fix:
            self.start_slot_pass(session_dir, "impl", "fix", self.report_time(15, 1), fix_pass=1)
            self.finish_slot_pass(session_dir, "impl", "completed", self.report_time(15, 3))
        self.team_slot = ""
        for index, target in enumerate(promises):
            _ = self.run_command(
                "eta", "--session-dir", str(session_dir), "--time", target,
                "--basis", "remaining retry checks", at=self.report_time(15, 10 + index),
            )
        if running_fix:
            # Two workers in one fix round must read as one running round.
            for offset, slot in enumerate(("impl", "test")):
                self.run_board(session_dir, "post", slot, "register", "up",
                               at=self.report_time(15, 20) + offset)
                self.run_board(session_dir, "role", slot, "fix", "retry repair",
                               at=self.report_time(15, 21) + offset)
                self.start_slot_pass(session_dir, slot, "fix", self.report_time(15, 22) + offset,
                                     called_model=f"gpt-{slot}", fix_pass=2)
            self.run_board(session_dir, "post", "impl", "status", "repairing retry recovery",
                           at=self.report_time(15, 30))
            self.run_board(session_dir, "post", "test", "blocked", "waiting for retry fixture",
                           at=self.report_time(15, 31))
            self.team_slot = ""
        return session_dir

    def short_progress(
        self, session_dir: Path, at: int, *, tables: bool = False, zone: str = "UTC",
    ) -> str:
        return self.run_command(
            "progress", *(["--tables"] if tables else []),
            "--session-dir", str(session_dir),
            "--project-raw-percent", "40", "--project-percent", "40",
            "--phase-raw-percent", "30", "--phase-percent", "30",
            "--cap-stage", "implementation", "--activity", "implementing",
            at=at, zone=zone,
        )

    @staticmethod
    def eta_report_line(report: str) -> str:
        return next(line for line in report.splitlines()
                    if line.startswith("ETA "))

    def assert_summary_without_round_table(self, report: str) -> None:
        rows = self.table_rows(report, [*SUMMARY_HEADER[:5], "Phases", *SUMMARY_HEADER[5:]])
        self.assertEqual([row[0] for row in rows], ["Project", "Phase 3"])
        self.assertFalse(any(line.startswith("| Stage ") for line in report.splitlines()), report)
        self.assertFalse(any(line.startswith("Earlier:") for line in report.splitlines()), report)

    def test_short_progress_keeps_promises_stage_and_worker_narration_without_tables(self) -> None:
        session_dir = self.short_report_fixture("short-workers")

        report = self.short_progress(session_dir, self.report_time(16))

        self.assertEqual(self.eta_report_line(report),
                         "ETA 18:30 (first 17:15, +1:15, moved 2×, 1 fix round + 1 running)")
        self.assertIn("**Phase 3: Retry handling**", report)
        self.assertIn("▸ **Fix 2 - implementing**", report)
        impl = next(line for line in report.splitlines() if "repairing retry recovery" in line)
        tester = next(line for line in report.splitlines() if "waiting for retry fixture" in line)
        for slot, model, state, worker in (
            ("impl", "gpt-impl", "running", impl), ("test", "gpt-test", "blocked", tester),
        ):
            self.assertIn(slot, worker)
            self.assertIn(model, worker)
            self.assertIn("fix", worker)
            self.assertIn(state, worker)
        self.assert_summary_without_round_table(report)

    def test_current_worker_notes_show_accepted_turn_settings_through_the_saved_slot(self) -> None:
        session_dir = self.short_report_fixture("turn-display")
        owner = fixture_member("showrunner", name="turn-owner")
        parent = fixture_member("unit", name="turn-unit", parent=owner.id,
                                worktree=staff.PresentWorktree(remote.local_machine(), self.working_dir))
        member = fixture_worker("full-worker-address", parent.id)
        state = self.read_state(session_dir)
        state[unit_runs.OWNER_FIELD] = parent.id
        _ = (session_dir / unit_runs.STATE_FILE).write_text(json.dumps(state))
        _ = (session_dir / "impl_worker_impl.json").write_text(json.dumps({
            "staff_id": member.id, "slot": "impl", "model": "legacy-identity",
            "turn_model": "gpt-current-turn", "turn_effort": "max"}))
        _ = (session_dir / "mesh_roster.json").write_text(json.dumps({member.id: {
            "staff_id": member.id, "status": "running", "model": "legacy-roster", "effort": "low",
            "turn_model": "legacy-roster", "turn_effort": "low"}}))
        _ = staff.rename(member.id, "renamed-turn-worker")
        report = self.short_progress(session_dir, self.report_time(16))
        worker = next(line for line in report.splitlines() if "repairing retry recovery" in line)
        self.assertIn("gpt-current-turn", worker)
        self.assertIn("max", worker)
        self.assertNotIn("legacy-identity", worker)
        self.assertNotIn("legacy-roster", worker)
        self.assertNotIn("gpt-impl", worker)

    def test_current_worker_notes_read_settings_without_a_roster_or_with_a_malformed_worker(self) -> None:
        for malformed in (False, True):
            with self.subTest(malformed=malformed):
                session_dir = self.short_report_fixture(f"turn-display-{malformed}")
                owner = fixture_member("showrunner", name=f"turn-display-owner-{malformed}")
                member = fixture_worker(f"full-worker-address-{malformed}", owner.id)
                state = self.read_state(session_dir)
                state["owner_staff_id"] = owner.id
                atomic_file.write_text_atomic(session_dir / unit_runs.STATE_FILE, json.dumps(state))
                atomic_file.write_text_atomic(session_dir / "impl_worker_impl.json", json.dumps({
                    "staff_id": member.id, "slot": "impl", "model": "legacy-identity", "effort": "low",
                    "turn_model": "gpt-current-turn", "turn_effort": "max"}))
                if malformed:
                    atomic_file.write_text_atomic(session_dir / "impl_worker_unrelated.json", "{broken")
                report = self.short_progress(session_dir, self.report_time(16))
                worker = next(line for line in report.splitlines() if "repairing retry recovery" in line)
                self.assertIn("gpt-current-turn", worker)
                self.assertIn("max", worker)
                self.assertNotIn("legacy-identity", worker)
                self.assertNotIn("legacy-roster", worker)
                self.assertNotIn("gpt-impl", worker)

    def test_short_progress_names_the_first_eta_and_completed_fix_round(self) -> None:
        session_dir = self.short_report_fixture("short-first", promises=("16:10",), running_fix=False)

        report = self.short_progress(session_dir, self.report_time(16))

        self.assertEqual(self.eta_report_line(report), "ETA 16:10 (on its first ETA, 1 fix round)")
        self.assert_summary_without_round_table(report)

    def test_short_progress_retains_each_worker_while_the_director_runs_an_activity(self) -> None:
        session_dir = self.short_report_fixture("short-concurrent-activity")
        _ = self.run_command(
            "start-activity", "--session-dir", str(session_dir),
            "--label", "Verify", "--activity", "checking the combined repair",
            at=self.report_time(15, 40),
        )

        report = self.short_progress(session_dir, self.report_time(16))

        for slot, model, state in (("impl", "gpt-impl", "running"), ("test", "gpt-test", "waiting")):
            worker = next(line for line in report.splitlines() if f"({slot})" in line)
            self.assertRegex(worker, rf"\({slot}\) fix \S+ {state} ·")
            self.assertIn(model, worker)
        self.assertIn("▸ **Fix 2 - implementing**", report)
        self.assert_summary_without_round_table(report)

    def test_short_eta_names_a_running_fix_round_without_zero_completed_rounds(self) -> None:
        session_dir = self.short_report_fixture("short-running-fix", completed_fix=False)

        report = self.short_progress(session_dir, self.report_time(16))

        self.assertEqual(self.eta_report_line(report),
                         "ETA 18:30 (first 17:15, +1:15, moved 2×, 1 fix round running)")

    def test_short_eta_includes_the_date_for_a_promise_on_a_different_local_day(self) -> None:
        session_dir = self.short_report_fixture("short-next-day", promises=("2026-10-17T16:10",))

        utc = self.short_progress(session_dir, self.report_time(16))
        eastern = self.short_progress(session_dir, self.report_time(16), zone="America/New_York")

        self.assertEqual(self.eta_report_line(utc),
                         "ETA Sat 17 Oct 16:10 (on its first ETA, 1 fix round + 1 running)")
        self.assertEqual(self.eta_report_line(eastern),
                         "ETA Sat 17 Oct 12:10 (on its first ETA, 1 fix round + 1 running)")

    def test_eta_fallback_uses_the_open_instance_when_phase_ids_match(self) -> None:
        session_dir = self.short_report_fixture("eta-set-aside", promises=("16:10",), running_fix=False)
        history = self.history_dir / "runs/eta-set-aside.jsonl"
        with history.open("a", encoding="utf-8") as stream:
            for event in self.read_events(session_dir.name):
                if event.get("event_type") in ("phase_started", "eta_stated"):
                    copy = {**event, "phase_instance_id": "set-aside"}
                    if event.get("event_type") == "eta_stated":
                        copy["eta_at"] = self.report_time(19)
                    _ = stream.write(json.dumps(copy) + "\n")
        with patch.object(phase_table, "build", side_effect=phase_table.NoPlan("fixture")):
            report = self.short_progress(session_dir, self.report_time(16))
        self.assertTrue(self.eta_report_line(report).startswith("ETA 16:10"), report)

    def test_short_eta_line_formats_promises_in_the_user_zone(self) -> None:
        session_dir = self.short_report_fixture("short-user-zone")

        report = self.short_progress(session_dir, self.report_time(16), zone="America/New_York")

        self.assertEqual(self.eta_report_line(report),
                         "ETA 14:30 (first 13:15, +1:15, moved 2×, 1 fix round + 1 running)")

    def test_short_progress_keeps_an_overdue_promise_instead_of_the_chain_schedule_end(self) -> None:
        session_dir = self.short_report_fixture("short-overdue")

        before = self.short_progress(session_dir, self.report_time(18, 31))
        later = self.short_progress(session_dir, self.report_time(19))

        for report in (before, later):
            self.assertEqual(self.eta_report_line(report),
                             "ETA 18:30 (passed, first 17:15, +1:15, moved 2×, 1 fix round + 1 running)")

    def test_short_report_between_windows_keeps_the_eta_and_workers(self) -> None:
        session_dir = self.short_report_fixture("short-between")
        _ = self.short_progress(session_dir, self.report_time(16))
        for offset, slot in enumerate(("impl", "test")):
            self.finish_slot_pass(session_dir, slot, "completed", self.report_time(16, 1) + offset)
        self.team_slot = ""
        state = session_dir / "progress_history_state.json"
        history = self.history_dir / "runs" / "short-between.jsonl"
        before = (state.read_bytes(), history.read_bytes())

        report = self.short_progress(session_dir, self.report_time(16, 10))

        self.assertEqual(self.eta_report_line(report),
                         "ETA 18:30 (first 17:15, +1:15, moved 2×, 3 fix rounds)")
        self.assertIn("repairing retry recovery", report)
        self.assertIn("waiting for retry fixture", report)
        self.assertIn("No pass or activity is open.", report)
        self.assert_summary_without_round_table(report)
        self.assertEqual((state.read_bytes(), history.read_bytes()), before)

    def test_tables_flag_adds_the_round_table_and_keeps_the_summary_and_eta_line(self) -> None:
        session_dir = self.short_report_fixture("short-tables")

        short = self.short_progress(session_dir, self.report_time(16))
        detailed = self.short_progress(session_dir, self.report_time(16), tables=True)

        self.assertEqual(self.eta_report_line(detailed), self.eta_report_line(short))
        self.assert_summary_without_round_table(short)
        header = [*SUMMARY_HEADER[:5], "Phases", *SUMMARY_HEADER[5:]]
        self.assertEqual(self.table_rows(detailed, header)[:2], self.table_rows(short, header))
        self.assertEqual(
            [row[0] for row in self.table_rows(
                detailed, [*SUMMARY_HEADER[:5], "Phases", *SUMMARY_HEADER[5:]],
            )[:2]],
            ["Project", "Phase 3"],
        )
        self.assertEqual(
            [row[0] for row in self.table_rows(
                detailed, ["Stage", "Start", "Elapsed", "Agent 1", "Agent 2", "Result"],
            )],
            ["Fix 1", "Fix 2"],
        )
        self.assertIn("repairing retry recovery", detailed)


    def test_short_report_keeps_the_stage_of_an_activity_after_its_phase_finished(self) -> None:
        session_dir = self.short_report_fixture("short-shrink", running_fix=False)
        _ = self.run_command("finish-phase", "--session-dir", str(session_dir),
                             "--status", "completed", at=self.report_time(16))
        _ = self.run_command("start-activity", "--session-dir", str(session_dir),
                             "--label", "shrink", "--activity", "recording the as-built phase",
                             at=self.report_time(16, 1))

        report = self.short_progress(session_dir, self.report_time(16, 2))

        stage = next(line for line in report.splitlines() if line.startswith("▸ "))
        self.assertIn("shrink", stage)
        self.assertIn("recording the as-built phase", stage)
        self.assertNotIn("No pass or activity is open.", report)
        self.assert_summary_without_round_table(report)

    def test_project_eta_uses_the_last_chain_finish_and_shifts_the_open_eta_band(self) -> None:
        session_dir, report = self.report_eta_chain("project-chain")
        row = next(line for line in report.splitlines() if line.startswith("| Project"))
        cells = [cell.strip() for cell in row.strip("|").split("|")]

        self.assertEqual(cells[1:4], ["38", "02:00:00", "today 18:54"])
        self.assertEqual(cells[-2:], ["today 18:44 (-00:10)", "today 19:14 (+00:20)"])
        with patch.dict(os.environ, {
            "UNIT_HISTORY_DIR": str(self.history_dir),
            "UNIT_NOW_EPOCH": str(int(datetime(2026, 10, 16, 18, tzinfo=UTC).timestamp())),
            "USER_ZONE": "UTC",
        }):
            record = phase_table.build(session_dir)
        assert isinstance(record.plan_finish, phase_table.PredictedFinish)
        self.assertEqual(record.plan_finish.at, datetime(2026, 10, 16, 18, 54, tzinfo=UTC))

    def test_project_eta_takes_the_phase_rows_band_when_the_stated_eta_has_no_range(self) -> None:
        _, report = self.report_eta_chain("project-unranged", ranged=False)
        rows = {line.split("|")[1].strip(): [cell.strip() for cell in line.strip("|").split("|")]
                for line in report.splitlines() if line.startswith(("| Project", "| Phase"))}
        project, phase = rows["Project"], rows["Phase 5"]

        def swing(cell: str) -> str:
            return cell.rsplit(" ", 1)[1]
        self.assertNotIn("—", project[-2:])
        self.assertEqual([swing(cell) for cell in project[-2:]], [swing(cell) for cell in phase[-2:]])
        self.assertEqual(project[3], "today 18:54")


    def test_eta_records_exact_and_ranged_events(self) -> None:
        now = int(datetime(2026, 10, 8, 12, tzinfo=UTC).timestamp())
        session_dir = self.start_run("eta-events", now - 100)
        self.start_phase(session_dir, now - 50)

        exact = self.run_command(
            "eta",
            "--session-dir",
            str(session_dir),
            "--time",
            "2026-10-08T13:00",
            "--basis",
            "the remaining checks took an hour last phase",
            at=now,
        )
        ranged = self.run_command(
            "eta",
            "--session-dir",
            str(session_dir),
            "--time",
            "2026-10-08T14:00",
            "--earliest",
            "2026-10-08T13:40",
            "--latest",
            "2026-10-08T14:30",
            "--basis",
            "the last two full gates took 100–150 minutes",
            at=now + 60,
        )

        self.assertEqual(exact, "ETA recorded: 13:00 UTC")
        self.assertEqual(ranged, "ETA recorded: 14:00 UTC")
        events = [
            event
            for event in self.read_events("eta-events")
            if event.get("event_type") == "eta_stated"
        ]
        self.assertEqual(len(events), 2)
        self.assertEqual([event.get("eta_phase_id") for event in events], ["3", "3"])
        self.assertEqual(
            events[0].get("eta_at"),
            datetime(2026, 10, 8, 13, tzinfo=UTC).timestamp(),
        )
        self.assertEqual(
            events[0].get("basis"),
            "the remaining checks took an hour last phase",
        )
        self.assertNotIn("eta_earliest_at", events[0])
        self.assertNotIn("eta_latest_at", events[0])
        self.assertEqual(
            events[1].get("eta_earliest_at"),
            datetime(2026, 10, 8, 13, 40, tzinfo=UTC).timestamp(),
        )
        self.assertEqual(
            events[1].get("eta_latest_at"),
            datetime(2026, 10, 8, 14, 30, tzinfo=UTC).timestamp(),
        )

    def test_eta_can_target_the_next_phase_while_another_is_active(self) -> None:
        now = int(datetime(2026, 10, 8, 12, tzinfo=UTC).timestamp())
        session_dir = self.start_run("eta-next-phase", now - 100)
        _ = self.run_command(
            "start-phase", "--session-dir", str(session_dir),
            "--phase-id", "2", "--phase-title", "Current delivery",
            at=now - 50,
        )
        active_phase = recorder_state.open_phases(self.read_state(session_dir))

        output = self.run_command(
            "eta", "--session-dir", str(session_dir),
            "--phase-id", "3", "--time", "13:00", "--basis", "checkpoint",
            at=now,
        )

        events = [event for event in self.read_events("eta-next-phase")
                  if event.get("event_type") == "eta_stated"]
        self.assertEqual(output, "ETA recorded: 13:00 UTC")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].get("eta_phase_id"), "3")
        self.assertEqual(events[0].get("phase_id"), "2")
        self.assertEqual(events[0].get("basis"), "checkpoint")
        self.assertEqual(
            events[0].get("eta_at"),
            datetime(2026, 10, 8, 13, tzinfo=UTC).timestamp(),
        )
        self.assertEqual(recorder_state.open_phases(self.read_state(session_dir)), active_phase)

    def test_eta_can_target_a_phase_without_an_active_phase(self) -> None:
        now = int(datetime(2026, 10, 8, 12, tzinfo=UTC).timestamp())
        session_dir = self.start_run("eta-before-phase", now - 100)

        _ = self.run_command(
            "eta", "--session-dir", str(session_dir),
            "--phase-id", "3", "--time", "13:00", "--basis", "checkpoint",
            at=now,
        )

        events = [event for event in self.read_events("eta-before-phase")
                  if event.get("event_type") == "eta_stated"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].get("eta_phase_id"), "3")
        self.assertFalse(events[0].get("phase_id"))
        self.assertEqual(self.read_state(session_dir)["phase"], {})

    def test_eta_uses_the_process_timezone(self) -> None:
        now = int(datetime(2026, 10, 8, 12, tzinfo=UTC).timestamp())
        session_dir = self.start_run("eta-local-zone", now - 100)
        self.start_phase(session_dir, now - 50)

        output = self.run_command(
            "eta",
            "--session-dir",
            str(session_dir),
            "--time",
            "2026-10-08T13:00",
            "--basis",
            "the measured final checks",
            at=now,
            zone="America/Los_Angeles",
        )

        self.assertEqual(output, "ETA recorded: 13:00 PDT")
        eta_events = [
            event
            for event in self.read_events("eta-local-zone")
            if event.get("event_type") == "eta_stated"
        ]
        self.assertEqual(len(eta_events), 1)
        self.assertEqual(
            eta_events[0].get("eta_at"),
            datetime(2026, 10, 8, 20, tzinfo=UTC).timestamp(),
        )

    def test_short_eta_uses_the_users_local_calendar_date(self) -> None:
        now = int(datetime(2026, 10, 8, 2, tzinfo=UTC).timestamp())
        session_dir = self.start_run("eta-local-date", now - 100)
        self.start_phase(session_dir, now - 50)

        output = self.run_command(
            "eta", "--session-dir", str(session_dir),
            "--time", "20:00", "--basis", "eta-command",
            at=now, zone="America/Los_Angeles",
        )

        events = [event for event in self.read_events("eta-local-date")
                  if event.get("event_type") == "eta_stated"]
        self.assertEqual(output, "ETA recorded: 20:00 PDT")
        self.assertEqual(len(events), 1)
        self.assertEqual(
            events[0].get("eta_at"),
            datetime(2026, 10, 8, 3, tzinfo=UTC).timestamp(),
        )

    def test_eta_refuses_invalid_times_without_recording_an_event(self) -> None:
        now = int(datetime(2026, 10, 8, 12, tzinfo=UTC).timestamp())
        cases = (
            (
                "past",
                ["--time", "2026-10-08T11:59"],
                "--time must not be in the past",
            ),
            (
                "past-short-time",
                ["--time", "11:59"],
                "--time must not be in the past",
            ),
            (
                "late-earliest",
                [
                    "--time",
                    "2026-10-08T13:00",
                    "--earliest",
                    "2026-10-08T13:01",
                    "--latest",
                    "2026-10-08T13:30",
                ],
                "--earliest must not be after --time",
            ),
            (
                "early-latest",
                [
                    "--time",
                    "2026-10-08T13:00",
                    "--earliest",
                    "2026-10-08T12:30",
                    "--latest",
                    "2026-10-08T12:59",
                ],
                "--latest must not be before --time",
            ),
            (
                "earliest-only",
                [
                    "--time",
                    "2026-10-08T13:00",
                    "--earliest",
                    "2026-10-08T12:30",
                ],
                "--earliest and --latest must be supplied together",
            ),
            (
                "latest-only",
                [
                    "--time",
                    "2026-10-08T13:00",
                    "--latest",
                    "2026-10-08T13:30",
                ],
                "--earliest and --latest must be supplied together",
            ),
        )
        for name, time_arguments, message in cases:
            with self.subTest(name=name):
                session_dir = self.start_run(f"eta-refused-{name}", now - 100)
                self.start_phase(session_dir, now - 50)
                result = self.run_failing_command(
                    "eta",
                    "--session-dir",
                    str(session_dir),
                    *time_arguments,
                    "--basis",
                    "measured gates",
                    at=now,
                )
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn(message, result.stderr)
                self.assertFalse(
                    any(
                        event.get("event_type") == "eta_stated"
                        for event in self.read_events(f"eta-refused-{name}")
                    )
                )

    def test_eta_refuses_a_time_the_local_clock_skips(self) -> None:
        now = int(datetime(2026, 10, 8, 12, tzinfo=UTC).timestamp())
        session_dir = self.start_run("eta-skipped-hour", now - 100)
        self.start_phase(session_dir, now - 50)

        result = self.run_failing_command(
            "eta",
            "--session-dir",
            str(session_dir),
            "--time",
            "2027-03-14T02:30",
            "--basis",
            "measured gates",
            at=now,
            zone="America/Los_Angeles",
        )

        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("--time is a time the local clock skips", result.stderr)
        self.assertFalse(
            any(
                event.get("event_type") == "eta_stated"
                for event in self.read_events("eta-skipped-hour")
            )
        )

    def test_eta_refuses_a_blank_basis(self) -> None:
        now = int(datetime(2026, 10, 8, 12, tzinfo=UTC).timestamp())
        session_dir = self.start_run("eta-blank-basis", now - 100)
        self.start_phase(session_dir, now - 50)

        result = self.run_failing_command(
            "eta",
            "--session-dir",
            str(session_dir),
            "--time",
            "2026-10-08T13:00",
            "--basis",
            "  ",
            at=now,
        )

        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("--basis must not be blank", result.stderr)
        self.assertFalse(
            any(
                event.get("event_type") == "eta_stated"
                for event in self.read_events("eta-blank-basis")
            )
        )

    def test_eta_requires_an_active_phase_without_an_explicit_phase_id(self) -> None:
        now = int(datetime(2026, 10, 8, 12, tzinfo=UTC).timestamp())
        session_dir = self.start_run("eta-no-phase", now - 100)

        result = self.run_failing_command(
            "eta",
            "--session-dir",
            str(session_dir),
            "--time",
            "2026-10-08T13:00",
            "--basis",
            "measured gates",
            at=now,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("An active phase is required", result.stderr)
        self.assertFalse(
            any(
                event.get("event_type") == "eta_stated"
                for event in self.read_events("eta-no-phase")
            )
        )

    def test_eta_refresh_failures_keep_the_event_and_success_output(self) -> None:
        parser = recorder_parser()
        now = int(datetime(2026, 10, 8, 12, tzinfo=UTC).timestamp())
        failures: tuple[
            tuple[str, subprocess.CompletedProcess[str] | BaseException], ...
        ] = (
            (
                "refused",
                subprocess.CompletedProcess(
                    [], 1, "", "target belongs to another unit\n"
                ),
            ),
            ("timeout", subprocess.TimeoutExpired(["phase_table.py"], 10)),
            ("launch", OSError("phase table unavailable")),
        )

        for name, refresh_result in failures:
            with self.subTest(name=name):
                session_dir = self.start_run(f"eta-refresh-{name}", now - 100)
                self.start_phase(session_dir, now - 50)
                self.record_production_member(session_dir)
                arguments = parser.parse_args(
                    [
                        "eta",
                        "--session-dir",
                        str(session_dir),
                        "--time",
                        "2026-10-08T13:00",
                        "--basis",
                        "the measured final checks",
                    ]
                )

                returned, stdout, stderr = self.invoke_handler(
                    recorder_handler("_eta"),
                    arguments,
                    at=now,
                    refresh_result=refresh_result,
                )

                self.assertIsNone(returned)
                self.assertEqual(stdout, "ETA recorded: 13:00 UTC\n")
                self.assertEqual(len(stderr.splitlines()), 1)
                self.assertTrue(stderr.startswith("phase table not written:"))
                events = [
                    event
                    for event in self.read_events(f"eta-refresh-{name}")
                    if event.get("event_type") == "eta_stated"
                ]
                self.assertEqual(len(events), 1)

    def test_phase_table_failure_does_not_change_recorder_command_results(self) -> None:
        parser = recorder_parser()
        started_at = 40_000

        def prepare(
            command: str,
            name: str,
        ) -> tuple[Callable[[argparse.Namespace], progress_history.InterruptedWorkerPasses | None], argparse.Namespace]:
            session_dir = self.start_run(name, started_at)
            if command != "start-phase":
                self.start_phase_and_pass(session_dir, started_at)
            if command == "finish-run":
                self.close_the_only_pass(session_dir, at=started_at + 20)
                _ = self.run_command(
                    "finish-phase",
                    "--session-dir",
                    str(session_dir),
                    "--status",
                    "completed",
                    at=started_at + 30,
                )
            self.record_production_member(session_dir)
            if command == "start-phase":
                arguments = parser.parse_args(
                    [
                        command,
                        "--session-dir",
                        str(session_dir),
                        "--phase-id",
                        "3",
                        "--phase-title",
                        "Retry handling",
                    ]
                )
                return recorder_handler("_start_phase"), arguments
            if command == "progress":
                arguments = parser.parse_args(
                    [
                        command,
                        "--session-dir",
                        str(session_dir),
                        "--raw-percent",
                        "30",
                        "--percent",
                        "30",
                        "--activity",
                        "implementing",
                    ]
                )
                return recorder_handler("_progress"), arguments
            if command == "finish-phase":
                arguments = parser.parse_args(
                    [
                        command,
                        "--session-dir",
                        str(session_dir),
                        "--status",
                        "completed",
                    ]
                )
                return recorder_handler("_finish_phase"), arguments
            arguments = parser.parse_args(
                [
                    command,
                    "--session-dir",
                    str(session_dir),
                    "--status",
                    "completed",
                ]
            )
            return recorder_handler("_finish_run"), arguments

        success = subprocess.CompletedProcess[str]([], 0, "", "")
        refusal = subprocess.CompletedProcess[str](
            [], 1, "", "target belongs to another unit\n"
        )
        for command in ("start-phase", "progress", "finish-phase", "finish-run"):
            with self.subTest(command=command):
                success_handler, success_arguments = prepare(
                    command, f"refresh-success-{command}"
                )
                failure_handler, failure_arguments = prepare(
                    command, f"refresh-failure-{command}"
                )
                successful = self.invoke_handler(
                    success_handler,
                    success_arguments,
                    at=started_at + 100,
                    refresh_result=success,
                )
                refused = self.invoke_handler(
                    failure_handler,
                    failure_arguments,
                    at=started_at + 100,
                    refresh_result=refusal,
                )

                self.assertEqual(refused[1], successful[1])
                if command == "finish-phase":
                    for returned, arguments in ((successful[0], success_arguments), (refused[0], failure_arguments)):
                        self.assertEqual(returned,
                            progress_history.InterruptedWorkerPasses(Path(cast(str, arguments.session_dir))))
                else:
                    self.assertEqual(refused[0], successful[0])
                started = command == "start-phase"
                self.assertEqual(successful[2], self.no_heading_note(f"refresh-success-{command}", "3") if started else "")
                self.assertEqual(
                    refused[2],
                    (self.no_heading_note(f"refresh-failure-{command}", "3") if started else "")
                    + "phase table not written: target belongs to another unit\n",
                )

    def test_progress_refresh_writes_the_production_phase_note(self) -> None:
        from scripts.production import fake_showrunner

        started_at = 70_000
        session_dir = self.start_run("refresh-end-to-end", started_at)
        self.start_phase_and_pass(session_dir, started_at)
        state = self.read_state(session_dir)
        plan_path = plan_history.resolve_plan_path(
            Path(cast(str, state["working_dir"])), cast(str, state["project_plan_doc"]))
        plan_text = plan_path.read_text(encoding="utf-8")
        _ = plan_path.write_text(
            plan_text + "### Phase 3 — Retry handling  · status: todo\n\n",
            encoding="utf-8",
        )
        self.record_production_member(session_dir)
        production_doc = self.working_dir / "docs" / "example-production.md"
        _ = production_doc.write_text(
            "\n".join(
                (
                    "# Example production",
                    "",
                    "- **Merge branch:** main",
                    "- **User zone:** UTC",
                    "",
                )
            ),
            encoding="utf-8",
        )
        notifier_dir = self.root / "notifier"
        sessions_dir = self.root / "notifier-sessions"
        _ = fake_showrunner.write_timer(
            notifier_dir,
            "Example",
            recorded_showrunner("Example", production_doc).current_session,
            "UTC",
            production_doc,
        )
        held = fake_showrunner.write_session(
            sessions_dir,
            "example-showrunner",
            recorded_showrunner("Example", production_doc).current_session,
        )
        self.addCleanup(held.close)
        vault_root = self.root / "vault" / "showrunners"
        vault_root.parent.mkdir(parents=True)
        history_paths_before = {
            path.relative_to(self.history_dir) for path in self.history_dir.rglob("*")
        }

        with patch.dict(
            os.environ,
            {
                "PHASE_TABLE_VAULT": str(vault_root),
                "NOTIFIER_STATE_DIR": str(notifier_dir),
                "NOTIFIER_SESSIONS_DIR": str(sessions_dir),
            },
        ):
            report = self.run_progress(session_dir, at=started_at + 100)

        note = vault_root / "Example" / "unit-a.md"
        self.assertTrue(note.is_file(), self.last_recorder_stderr)
        unit = staff.snapshot().by_path("Example/unit-a")
        assert unit is not None
        self.assertEqual(note.read_text(encoding="utf-8").splitlines()[:8], [
            "---", "phase_table: true", f"unit: {unit.id}",
            'now: "Phase 3 of 1 — Retry handling"', "---", "", "# unit-a", "",
        ])
        self.assertIn("**Phase 3 of 1 — Retry handling**", note.read_text(encoding="utf-8"))
        self.assertIn("| Phase 3 |", report)
        self.assertEqual(
            [path.relative_to(vault_root) for path in vault_root.rglob("*.md")],
            [Path("Example/unit-a.md")],
        )
        self.assertEqual(
            {path.relative_to(self.history_dir) for path in self.history_dir.rglob("*")},
            history_paths_before,
        )

    def test_eta_refresh_rewrites_the_production_phase_note(self) -> None:
        from scripts.production import fake_showrunner

        now = int(datetime(2026, 10, 8, 12, tzinfo=UTC).timestamp())
        session_dir = self.start_run("eta-refresh-end-to-end", now - 100)
        self.start_phase(session_dir, now - 50)
        state = self.read_state(session_dir)
        plan_path = plan_history.resolve_plan_path(
            Path(cast(str, state["working_dir"])), cast(str, state["project_plan_doc"]))
        plan_text = plan_path.read_text(encoding="utf-8")
        _ = plan_path.write_text(
            plan_text + "### Phase 3 — Retry handling  · status: todo\n\n",
            encoding="utf-8",
        )
        self.record_production_member(session_dir)
        production_doc = self.working_dir / "docs" / "example-production.md"
        _ = production_doc.write_text(
            "\n".join(
                (
                    "# Example production",
                    "",
                    "- **Merge branch:** main",
                    "- **User zone:** UTC",
                    "",
                )
            ),
            encoding="utf-8",
        )
        notifier_dir = self.root / "notifier"
        sessions_dir = self.root / "notifier-sessions"
        _ = fake_showrunner.write_timer(
            notifier_dir,
            "Example",
            recorded_showrunner("Example", production_doc).current_session,
            "UTC",
            production_doc,
        )
        held = fake_showrunner.write_session(
            sessions_dir,
            "example-showrunner",
            recorded_showrunner("Example", production_doc).current_session,
        )
        self.addCleanup(held.close)
        vault_root = self.root / "vault" / "showrunners"
        vault_root.parent.mkdir(parents=True)

        result = self.run_command(
            "eta",
            "--session-dir",
            str(session_dir),
            "--time",
            "2026-10-08T13:00",
            "--basis",
            "the measured final checks",
            at=now,
        )

        self.assertEqual(result, "ETA recorded: 13:00 UTC")
        note = vault_root / "Example" / "unit-a.md"
        self.assertTrue(note.is_file(), self.last_recorder_stderr)
        note_text = note.read_text(encoding="utf-8")
        self.assertIn("phase_table: true", note_text)
        self.assertIn("| Phase | What it delivers | Status |", note_text)
        self.assertNotIn("| ETA", note_text)


    def start_numbered_phase(
        self, session_dir: Path, phase_id: str, at: int, *extra: str
    ) -> None:
        _ = self.run_command(
            "start-phase",
            "--session-dir",
            str(session_dir),
            "--phase-id",
            phase_id,
            "--phase-title",
            f"Phase {phase_id} work",
            *extra,
            at=at,
        )

    def finish_numbered_phase(self, session_dir: Path, at: int, *extra: str) -> None:
        _ = self.run_command(
            "finish-phase",
            "--session-dir",
            str(session_dir),
            "--status",
            "completed",
            *extra,
            at=at,
        )

    def phase_events(self, name: str, event_type: str) -> list[dict[str, object]]:
        return [event for event in self.read_events(name) if event.get("event_type") == event_type]

    def open_phase_ids(self, session_dir: Path) -> list[str]:
        return recorder_state.open_phase_ids(self.read_state(session_dir))

    def test_start_phase_restores_ownership_after_a_checkpoint_release(self) -> None:
        started_at = 40_000
        session_dir = self.start_run("reopen-released-phase", started_at, unit_owned=True)
        self.start_numbered_phase(session_dir, "6", started_at + 10)
        directory = phase_reservation.phase_directory(session_dir, "6")
        _ = phase_reservation.enroll(directory, "6", "board_ready")
        _ = phase_reservation.record_active(directory, phase_reservation.Acquisition("r1", "c1", "a" * 40))
        phase_reservation.committed(directory, "b" * 40)
        self.assertTrue(phase_reservation.clear(directory, "b" * 40))
        marker = directory / "reservation_released"
        self.assertEqual(marker.read_text().strip(), "b" * 40)
        self.assertEqual(phase_reservation.open_phases(session_dir), [])
        self.finish_numbered_phase(session_dir, started_at + 20)
        self.start_numbered_phase(session_dir, "6", started_at + 30)
        self.assertFalse(marker.exists())
        self.assertEqual(phase_reservation.read_state(directory)["kind"], "enrolled_awaiting_first_touch")
        owners = phase_reservation.attribute(phase_reservation.open_phases(session_dir), ["unlisted.rs"])
        self.assertEqual([phase.phase for phase in owners.by_phase], ["6"])
        self.assertEqual(owners.refused, [])

    def model_phase_source(self) -> Path:
        root = self.root.resolve()
        config = model_worktree_environment(root, self.config_file.parent)
        self.enterContext(patch.dict(os.environ, config))
        source = root / "rust" / "fixture"
        source.parent.mkdir()
        return source

    def test_reused_phase_id_claims_its_new_worktree_and_baselines(self) -> None:
        source = self.model_phase_source()
        _ = subprocess.run(["git", "init", "-q", "-b", "feature/rubric", str(source)],
                           check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS)

        def git(root: Path, *arguments: str) -> str:
            return subprocess.run(
                ["git", "-C", str(root), "-c", "user.name=Test",
                 "-c", "user.email=test@example.invalid", *arguments],
                capture_output=True, text=True, check=True, timeout=TEST_HANG_GUARD_SECS,
            ).stdout.strip()

        _ = git(source, "commit", "--allow-empty", "-qm", "base")
        self.working_dir = make_fixture_worktree(source, "reservation", "home")
        session_dir = self.start_run("reused-57c", 40_000, unit_owned=True)
        self.start_numbered_phase(session_dir, "57c", 40_010)
        directory = phase_reservation.phase_directory(session_dir, "57c")
        _ = phase_reservation.enroll(directory, "57c", "unconfigured")
        _ = git(self.working_dir, "add", ".")
        _ = git(self.working_dir, "commit", "-qm", "home baseline")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(phase_reservation.main([
                "claim", "--session-dir", str(session_dir), "--phase", "57c",
                "--repo", str(self.working_dir),
            ]), 0)
        old_head = git(self.working_dir, "rev-parse", "HEAD")
        self.finish_numbered_phase(session_dir, 40_020)

        checkout = make_fixture_worktree(self.working_dir, "reservation", "p57c")
        _ = (checkout / "new.txt").write_text("new start\n", encoding="utf-8")
        _ = git(checkout, "add", "new.txt")
        _ = git(checkout, "commit", "-qm", "phase baseline")
        _ = (checkout / "dirty.txt").write_text("present before dispatch\n", encoding="utf-8")
        new_head = git(checkout, "rev-parse", "HEAD")
        self.assertNotEqual(new_head, old_head)

        self.start_numbered_phase(session_dir, "57c", 40_030)
        for name in (phase_reservation.WORKTREE_FILE, phase_reservation.BASELINE_FILE,
                     phase_reservation.BASELINE_STATUS_FILE):
            self.assertFalse((directory / name).exists(), name)
        state = self.read_state(session_dir)
        self.assertNotIn("working_dir", state)
        current = pass_recorder.staff_directory(state, staff.snapshot())
        self.assertEqual(current["working_dir"], str(self.working_dir))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(phase_reservation.main([
                "claim", "--session-dir", str(session_dir), "--phase", "57c", "--repo", str(checkout),
            ]), 0)
        self.assertEqual((directory / phase_reservation.WORKTREE_FILE).read_text(), str(checkout) + "\n")
        self.assertEqual((directory / phase_reservation.BASELINE_FILE).read_text(), new_head + "\n")
        self.assertEqual((directory / phase_reservation.BASELINE_STATUS_FILE).read_text(), "?? dirty.txt\n")
        owners = phase_reservation.attribute(phase_reservation.open_phases(session_dir), ["new.txt"], checkout)
        self.assertIsInstance(owners, phase_reservation.Attribution)
        if isinstance(owners, phase_reservation.Attribution):
            self.assertEqual([phase.phase for phase in owners.by_phase], ["57c"])
            self.assertEqual(owners.refused, [])

    def test_explicit_phase_checkout_stays_selected_after_the_staff_folder_moves(self) -> None:
        source = self.model_phase_source()
        _ = subprocess.run(["git", "init", "-q", str(source)], capture_output=True, check=True)
        _ = subprocess.run(["git", "-C", str(source), "-c", "user.name=Test",
                            "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-qm", "phase"],
                           capture_output=True, check=True)
        self.working_dir = make_fixture_worktree(source, "reservation", "home")
        run = self.start_run("phase-checkout", 40_000, unit_owned=True)
        self.start_numbered_phase(run, "4a", 40_010)
        row = unit_runs.run_owner(self.read_state(run), staff.snapshot())
        assert isinstance(row, staff.StaffRow)
        checkout = make_fixture_worktree(source, "reservation", "p4a")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(phase_reservation.main([
                "claim", "--session-dir", str(run), "--phase", "4a", "--repo", str(checkout),
            ]), 0)
        directory = phase_reservation.phase_directory(run, "4a")
        state = run / unit_runs.STATE_FILE
        before = state.read_bytes()
        moved = self.root / "moved-home"
        _ = self.working_dir.rename(moved)
        _ = staff.set_worktree(row.id, staff.PresentWorktree("natedev", moved), expected=row.worktree)
        with chdir(self.root):
            self.assertEqual(phase_reservation.phase_worktree(directory).root, checkout)
            self.assertEqual(phase_reservation.home_worktree(directory), moved)
        self.assertEqual(state.read_bytes(), before)

    def test_reopening_a_phase_with_a_held_reservation_preserves_its_records(self) -> None:
        for command in (["init", "-q"], ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                          "commit", "--allow-empty", "-qm", "checkpoint"]):
            _ = subprocess.run(["git", "-C", str(self.working_dir), *command], check=True,
                               capture_output=True, timeout=TEST_HANG_GUARD_SECS)
        checkpoint = phase_reservation.commit_id(self.working_dir, "HEAD")
        board = {"reservation_id": "r1", "lifecycle": {"status": "outstanding", "protected_tip": checkpoint}}
        for kind in (phase_reservation.ACTIVE, phase_reservation.PENDING):
            with self.subTest(kind=kind):
                session_dir = self.start_run(f"held-{kind}", 40_000)
                self.start_numbered_phase(session_dir, "45", 40_010)
                directory = phase_reservation.phase_directory(session_dir, "45")
                _ = phase_reservation.enroll(directory, "45", "board_ready")
                _ = phase_reservation.record_active(
                    directory, phase_reservation.Acquisition("r1", "c1", checkpoint))
                if kind == phase_reservation.PENDING:
                    phase_reservation.committed(directory, checkpoint)
                for name, text in (
                    (phase_reservation.WORKTREE_FILE, str(self.working_dir)),
                    (phase_reservation.BASELINE_FILE, "a" * 40),
                    (phase_reservation.BASELINE_STATUS_FILE, "?? existing.txt\n"),
                ):
                    _ = (directory / name).write_text(text, encoding="utf-8")
                self.finish_numbered_phase(session_dir, 40_020)
                recovery = [("clear", "--released")]
                if kind == phase_reservation.ACTIVE:
                    recovery.insert(0, ("committed", "--commit"))
                for verb, option in recovery:
                    before = {path: path.read_bytes() for path in directory.iterdir() if path.is_file()}
                    state = (session_dir / plan_history.STATE_FILENAME).read_bytes()
                    with patch.object(phase_reservation, "_reservation_board_data", return_value=board) as read_board:
                        result = self.run_failing_command(
                            "start-phase", "--session-dir", str(session_dir), "--phase-id", "45",
                            "--phase-title", "New start", at=40_030,
                        )
                    if verb == "committed":
                        read_board.assert_called_once_with(self.working_dir, "r1")
                    else:
                        read_board.assert_not_called()
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual((session_dir / plan_history.STATE_FILENAME).read_bytes(), state)
                    self.assertEqual({path: path.read_bytes() for path in before}, before)
                    _, command, _ = result.stderr.strip().split("`")
                    arguments = shlex.split(command)[2:]
                    self.assertEqual(arguments, [verb, "--session-dir", str(session_dir), "--phase", "45",
                                                 "--repo", str(self.working_dir), option, checkpoint])
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(phase_reservation.main(arguments), 0)
                self.start_numbered_phase(session_dir, "45", 40_040)
                self.assertEqual(self.open_phase_ids(session_dir), ["45"])
                self.assertEqual(phase_reservation.read_state(directory)["kind"], phase_reservation.AWAITING_FIRST_TOUCH)

    def test_reopening_a_phase_with_a_gone_checkout_keeps_an_outstanding_reservation(self) -> None:
        checkpoint = commit_repository(self.working_dir, "Checkpoint", allow_empty=True)
        session_dir = self.start_run("gone-checkout", 40_000, unit_owned=True)
        self.start_numbered_phase(session_dir, "45", 40_010)
        directory = phase_reservation.phase_directory(session_dir, "45")
        _ = phase_reservation.enroll(directory, "45", "board_ready")
        self.assertTrue(phase_reservation.record_active(directory, phase_reservation.Acquisition("r1", "c1", checkpoint)))
        missing = self.root / "gone"
        _ = (directory / phase_reservation.WORKTREE_FILE).write_text(str(missing), encoding="utf-8")
        self.finish_numbered_phase(session_dir, 40_020)

        before = {path: path.read_bytes() for path in directory.iterdir() if path.is_file()}
        history = (session_dir / plan_history.STATE_FILENAME).read_bytes()
        board = {"reservation_id": "r1", "lifecycle": {"status": "outstanding", "protected_tip": checkpoint}}
        with patch.object(phase_reservation, "_reservation_board_data", return_value=board) as read_board:
            result = self.run_failing_command(
                "start-phase", "--session-dir", str(session_dir), "--phase-id", "45",
                "--phase-title", "New start", at=40_030,
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"because {missing} is missing", result.stderr)
        read_board.assert_called_once_with(self.working_dir, "r1")
        self.assertIn("reservation r1 as outstanding", result.stderr)
        self.assertNotIn("--released", result.stderr)
        self.assertEqual((session_dir / plan_history.STATE_FILENAME).read_bytes(), history)
        self.assertEqual({path: path.read_bytes() for path in directory.iterdir() if path.is_file()}, before)
        self.assertEqual(self.open_phase_ids(session_dir), [])

    def test_an_open_phase_retry_keeps_its_claim_from_any_cwd(self) -> None:
        source = self.model_phase_source()
        _ = subprocess.run(["git", "init", "-q", str(source)], check=True, capture_output=True,
                           timeout=TEST_HANG_GUARD_SECS)
        _ = subprocess.run(
            ["git", "-C", str(source), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "commit", "--allow-empty", "-qm", "phase baseline"],
            check=True, capture_output=True, timeout=TEST_HANG_GUARD_SECS,
        )
        self.working_dir = make_fixture_worktree(source, "reservation", "home")
        checkout = make_fixture_worktree(source, "reservation", "p57c")
        for name, extra in (("retry-57c", ()),
                            ("retry-backfilled-57c", ("--started-at", "1970-01-01T11:06:45+00:00"))):
            with self.subTest(name=name):
                session_dir = self.start_run(name, 40_000, unit_owned=True)
                with chdir(self.working_dir):
                    self.start_numbered_phase(session_dir, "57c", 40_010, *extra)
                directory = phase_reservation.phase_directory(session_dir, "57c")
                _ = phase_reservation.enroll(directory, "57c", "unconfigured")
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(phase_reservation.main([
                        "claim", "--session-dir", str(session_dir), "--phase", "57c", "--repo", str(checkout),
                    ]), 0)
                state = (session_dir / plan_history.STATE_FILENAME).read_bytes()
                events = self.read_events(name)
                records = {path: path.read_bytes() for path in directory.iterdir() if path.is_file()}
                for cwd in (self.working_dir, checkout, self.root):
                    with self.subTest(cwd=cwd), chdir(cwd):
                        self.start_numbered_phase(session_dir, "57c", 40_020, *extra)
                        self.assertEqual((session_dir / plan_history.STATE_FILENAME).read_bytes(), state)
                        self.assertEqual(self.read_events(name), events)
                        self.assertEqual({path: path.read_bytes() for path in directory.iterdir()
                                          if path.is_file()}, records)

    def test_an_open_phase_refuses_a_restart_in_another_worktree(self) -> None:
        session_dir = self.start_run("still-open-57c", 40_000)
        self.start_numbered_phase(session_dir, "57c", 40_010)
        directory = phase_reservation.phase_directory(session_dir, "57c")
        worktree = directory / phase_reservation.WORKTREE_FILE
        _ = worktree.write_text(str(self.working_dir) + "\n", encoding="utf-8")
        scratch = self.root / "scratch"
        _ = subprocess.run(["git", "init", "-q", str(scratch)], check=True, capture_output=True,
                           timeout=TEST_HANG_GUARD_SECS)
        state = (session_dir / plan_history.STATE_FILENAME).read_bytes()
        with chdir(scratch):
            result = self.run_failing_command(
                "start-phase", "--session-dir", str(session_dir), "--phase-id", "57c",
                "--phase-title", "New start", at=40_020,
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr.strip(),
                         f"Phase 57c is already open in {self.working_dir}; finish it before restarting in {scratch}.")
        self.assertEqual((session_dir / plan_history.STATE_FILENAME).read_bytes(), state)
        self.assertEqual(worktree.read_text(), str(self.working_dir) + "\n")

    def test_open_phase_reader_tracks_start_finish_and_reopen_without_writing(self) -> None:
        started_at = 40_000
        session_dir = self.start_run("open-phase-reader", started_at)
        state_path = session_dir / plan_history.STATE_FILENAME
        self.assertEqual(recorder_state.read_open_phase_ids(session_dir), [])
        self.start_numbered_phase(session_dir, "6", started_at + 10)
        self.start_numbered_phase(session_dir, "18", started_at + 20)
        before = state_path.read_bytes()
        self.assertEqual(recorder_state.read_open_phase_ids(session_dir), ["6", "18"])
        self.assertEqual(state_path.read_bytes(), before)
        self.finish_numbered_phase(session_dir, started_at + 30, "--phase-id", "6")
        self.assertEqual(recorder_state.read_open_phase_ids(session_dir), ["18"])
        self.finish_numbered_phase(session_dir, started_at + 40)
        self.assertEqual(recorder_state.read_open_phase_ids(session_dir), [])
        directory = phase_reservation.phase_directory(session_dir, "6")
        _ = phase_reservation.enroll(directory, "6", "board_ready")
        _ = phase_reservation.clear(directory)
        self.start_numbered_phase(session_dir, "6", started_at + 50)
        self.assertEqual(recorder_state.read_open_phase_ids(session_dir), ["6"])
        self.assertEqual(phase_reservation.read_state(directory)["kind"], "enrolled_awaiting_first_touch")
        missing = session_dir / "not-a-run"
        self.assertEqual(recorder_state.read_open_phase_ids(missing), [])
        self.assertFalse(missing.exists())

    def test_a_phase_started_while_another_is_open_leaves_the_older_one_open(self) -> None:
        started_at = 40_000
        session_dir = self.start_run("overlapping-phases", started_at, unit_owned=True)
        self.start_numbered_phase(session_dir, "6", started_at + 10)
        self.start_slot_pass(session_dir, "impl", "impl", started_at + 20)
        self.team_slot = ""
        self.start_numbered_phase(session_dir, "18", started_at + 100)

        self.assertNotIn("anomaly:", self.last_recorder_stderr)
        self.assertEqual(self.open_phase_ids(session_dir), ["6", "18"])
        self.assertEqual(self.pass_slots(session_dir)["impl"]["status"], "active")
        self.assertEqual(self.phase_events("overlapping-phases", "phase_finished"), [])

        self.finish_slot_pass(session_dir, "impl", "completed", started_at + 150)
        finished_pass = self.phase_events("overlapping-phases", "pass_finished")[-1]
        self.assertEqual(finished_pass.get("phase_id"), "6")

        self.team_slot = ""
        self.finish_numbered_phase(session_dir, started_at + 200, "--phase-id", "18")
        self.assertEqual(self.open_phase_ids(session_dir), ["6"])
        self.finish_numbered_phase(session_dir, started_at + 300, "--phase-id", "6")
        finished = self.phase_events("overlapping-phases", "phase_finished")
        self.assertEqual(
            [(event.get("phase_id"), event.get("phase_elapsed_seconds")) for event in finished],
            [("18", 100), ("6", 290)],
        )

        self.start_numbered_phase(session_dir, "19", started_at + 400)
        self.start_numbered_phase(session_dir, "20", started_at + 500)
        self.assertEqual(self.open_phase_ids(session_dir), ["19", "20"])
        self.assertEqual(self.last_recorder_stderr, self.no_heading_note("overlapping-phases", "20"))

    def test_four_open_phases_keep_separate_passes_checkpoints_waits_and_etas(self) -> None:
        base = 40_000
        session = self.start_run("four-open-phases", base)
        arguments = ("--session-dir", str(session))
        ids = ("75", "76", "77", "78")
        commit = self.fixture_commit("four open phases")
        expected: dict[str, tuple[int, str]] = {}
        for index, phase_id in enumerate(ids):
            started = base + index * 10
            self.start_numbered_phase(session, phase_id, started)
            self.assertEqual(self.last_recorder_stderr, self.no_heading_note("four-open-phases", phase_id))
            self.start_slot_pass(session, f"worker-{index}", "impl", started + 1,
                                 "gpt-called", 0, "--phase-id", phase_id)
            self.team_slot = ""
            _ = self.run_command("checkpoint", *arguments, "--phase", phase_id,
                                 "--commit", commit, at=started + 2)
            _ = self.run_command("start-wait", *arguments, "--phase-id", phase_id,
                                 "--owner-session", "fixture-director", "--kind", "WaitingForUser", at=started + 3)
            eta = f"13:{index:02d}"
            _ = self.run_command("eta", *arguments, "--phase-id", phase_id, "--time", eta,
                                 "--basis", "remaining checks", at=started + 4)
            _ = self.run_command("progress", *arguments, "--phase-id", phase_id,
                                 "--raw-percent", "25", "--percent", "25", "--activity",
                                 f"working on {phase_id}", at=started + 5)
            expected[phase_id] = (started, eta)

        self.assertEqual(self.open_phase_ids(session), list(ids))
        state_path = session / plan_history.STATE_FILENAME
        before = state_path.read_bytes()
        events_before = self.read_events(session.name)
        report = self.run_command("progress", *arguments, "--all", at=base + 120)
        for phase_id, (started, eta) in expected.items():
            seconds = base + 120 - started
            self.assertIn(f"Phase {phase_id}: Phase {phase_id} work · 00:{seconds // 60:02d}:{seconds % 60:02d}"
                          + f" elapsed · 25% · ETA {eta}", report)
        for verb, options in (
            ("finish-phase", ("--status", "completed")),
            ("progress", ("--activity", "an unnamed report")),
            ("eta", ("--time", "13:00", "--basis", "unnamed")),
            ("start-wait", ("--kind", "WaitingForUser")),
            ("checkpoint", ("--commit", "b" * 40)),
        ):
            with self.subTest(verb=verb):
                refused = self.run_failing_command(verb, *arguments, *options, at=base + 120)
                self.assertEqual(refused.returncode, 1)
                self.assertEqual(refused.stderr.splitlines(),
                                 ["Several phases are open (75, 76, 77, 78). Name one with --phase-id."])
        self.assertEqual(state_path.read_bytes(), before)
        self.assertEqual(self.read_events(session.name), events_before)

        order = ("77", "75", "78", "76")
        for offset, phase_id in enumerate(order):
            finished = base + 200 + offset * 10
            self.finish_numbered_phase(session, finished, "--phase-id", phase_id)
            self.assertEqual(self.open_phase_ids(session),
                             [candidate for candidate in ids if candidate not in order[:offset + 1]])
        for verb in ("pass_started", "checkpoint", "eta_stated", "progress_reported", "wait_started", "wait_unclosed"):
            events = self.phase_events(session.name, verb)
            self.assertCountEqual([event["phase_id"] for event in events], ids, verb)
        ended = self.phase_events(session.name, "phase_finished")
        self.assertEqual([(event["phase_id"], event["phase_elapsed_seconds"]) for event in ended],
                         [(phase_id, base + 200 + offset * 10 - expected[phase_id][0])
                          for offset, phase_id in enumerate(order)])

    def test_finishing_an_older_open_phase_leaves_the_current_one_and_its_workers(self) -> None:
        started_at = 41_000
        session_dir = self.start_run("finish-older-phase", started_at)
        self.start_numbered_phase(session_dir, "6", started_at + 10)
        self.start_slot_pass(session_dir, "impl", "impl", started_at + 20)
        self.team_slot = ""
        self.start_numbered_phase(session_dir, "18", started_at + 100)
        self.start_slot_pass(session_dir, "review", "review", started_at + 110, "gpt-called", 0, "--phase-id", "18")
        self.team_slot = ""

        for phase_id in ("6", "18"):
            _ = self.run_command("start-activity", "--session-dir", str(session_dir), "--phase-id", phase_id,
                                 "--label", "Check", "--activity", f"check phase {phase_id}", at=started_at + 115)
        self.finish_numbered_phase(session_dir, started_at + 200, "--phase-id", "6")
        closed, = self.phase_events(session_dir.name, "activity_finished")
        self.assertEqual((closed["phase_id"], closed["status"]), ("6", "interrupted"))

        self.assertEqual(self.open_phase_ids(session_dir), ["18"])
        slots = self.pass_slots(session_dir)
        self.assertEqual(slots["impl"]["status"], "interrupted")
        self.assertEqual(slots["review"]["status"], "active")
        finished = self.phase_events("finish-older-phase", "phase_finished")[-1]
        self.assertEqual(finished.get("phase_id"), "6")
        self.assertNotIn("pass_instance_id", finished)

    def test_item_checkpoint_and_next_start_before_delivery(self) -> None:
        from scripts.production import list_records, list_settings, the_list
        from scripts.production.staff_test_support import fixture_list_producer

        self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(self.root)}))
        keeper = fixture_list_producer().id
        owner = fixture_member("showrunner", name="item-owner").id
        list_settings.write_model(list_records.folder(keeper), list_settings.Model.NEW)
        item = the_list.add(keeper, "Fix the page", owner=owner, source="nate",
                            changes={"item_type": list_records.ItemType.BUG, "state": list_records.ItemState.WORKING})
        assert isinstance(item.opened, datetime)
        start = int(item.opened.timestamp()) + 1
        run = self.start_run("item-checkpoint", start, unit_owned=True)
        plan = self.working_dir / "docs" / "item-checkpoint.md"
        text = plan.read_text() + "\n## Phases\n\n### Phase 99 — Other work  · status: todo\n"
        _ = plan.write_text(text)
        phase = str(item.number)
        self.start_numbered_phase(run, phase, start + 1, "--item", item.id)
        self.start_numbered_phase(run, phase, start + 2, "--item", item.id)
        store = list_records.item_store(keeper)
        lock = store.lock_path()
        lock.unlink()
        lock.mkdir()
        try:
            self.start_slot_pass(run, "review", "review", start + 3)
            self.assertIn(item.id, self.last_recorder_stderr)
            self.assertEqual(self.pass_slots(run)["review"]["kind"], "review")
        finally:
            lock.rmdir()
        self.finish_slot_pass(run, "review", "completed", start + 4)
        commit = self.fixture_commit("Item checkpoint")
        command = ("checkpoint", "--session-dir", str(run), "--phase-id", phase, "--commit", commit)
        event = self.run_command(*command, at=start + 5)
        self.assertEqual(self.run_command(*command, at=start + 6), event)
        self.finish_numbered_phase(run, start + 7, "--phase-id", phase)
        self.start_numbered_phase(run, "2", start + 8, "--item", "L2")
        late = self.run_command(*command[:-1], self.fixture_commit("Late checkpoint"), "--closed", at=start + 9)
        saved = list_records.load(keeper, item.id)
        self.assertIs(saved.state, list_records.ItemState.WORKING)
        self.assertIs(list_records.shown_step(saved), list_records.WorkStep.MERGING)
        self.assertEqual([entry.what.event_id for entry in saved.log if isinstance(entry.what, list_records.StepStarted)
                          and entry.what.step is list_records.WorkStep.MERGING], [event, late])
        self.assertEqual(recorder_state.open_phase_ids(self.read_state(run)), ["2"])
        self.assertEqual(plan.read_text(), text)
        self.finish_numbered_phase(run, start + 10, "--phase-id", "2")
        rejected = self.run_failing_command("start-phase", "--session-dir", str(run), "--phase-id", "98",
                                            "--phase-title", "Missing phase", "--item", item.id, at=start + 11)
        self.assertIn("Phase 98 has no heading in", rejected.stderr)
        self.start_numbered_phase(run, "99", start + 12, "--item", item.id)
        self.start_numbered_phase(run, "99", start + 13, "--item", item.id)
        planned = work_record.read(phase_paths.phase_directory(run, "99"))
        self.assertEqual(planned, work_record.WorkRecord(work_record.WorkKind.PHASE, "99", item.id,
                                                        pass_recorder.iso_time(start + 12)))

    def test_a_phase_records_its_work_and_its_end(self) -> None:
        started_at = 42_000
        session_dir = self.start_run("work-record", started_at)
        plan = self.working_dir / "docs" / "work-record.md"
        _ = plan.write_text(plan.read_text(encoding="utf-8") + "\n## Phases\n\n### Phase 6 — Work  · status: todo\n",
                            encoding="utf-8")
        order = self.root / "order.md"
        _ = order.write_text("Goal\n\nList 2899\n", encoding="utf-8")

        def saved(phase_id: str) -> work_record.WorkRecord:
            record = work_record.read(phase_paths.phase_directory(session_dir, phase_id))
            assert isinstance(record, work_record.WorkRecord), record
            return record

        def work_folder(phase_id: str, at: int, *extra: str) -> Path:
            return Path(self.run_command("work-folder", "--session-dir", str(session_dir), "--phase-id", phase_id,
                                         *extra, at=at).strip())

        # A folder made before the start has a record of open work. The start keeps the folder and gives the final kind.
        early = work_folder("6", started_at + 1, "--item", "L2899")
        for at in (started_at + 1, started_at + 2):
            self.assertEqual(work_folder("6", at), early)
            self.assertEqual(saved("6"), work_record.WorkRecord(
                work_record.WorkKind.TASK, "6", "L2899", pass_recorder.iso_time(started_at + 1)))

        for phase_id, extra, kind, item in (
                ("6", ("--work-order-file", str(order)), "phase", "L2899"),
                ("l2217fail", (), "item", "L2217"),
                ("ticket-1", ("--kind", "style"), "style", ""),
                ("oGrp415", ("--kind", "merge", "--item", "L12"), "merge", "L12"),
                ("adhoc", (), "task", "")):
            with self.subTest(phase=phase_id):
                self.start_numbered_phase(session_dir, phase_id, started_at + 10, *extra)
                self.assertEqual(saved(phase_id), work_record.WorkRecord(
                    work_record.WorkKind(kind), phase_id, item, pass_recorder.iso_time(started_at + 10)))
                record = saved(phase_id)
                folder = phase_paths.phase_directory(session_dir, phase_id)
                (folder / work_record.FILE).unlink()
                self.assertEqual(work_folder(phase_id, started_at + 15), folder)
                self.assertEqual(saved(phase_id), record)
        self.assertEqual(phase_paths.phase_directory(session_dir, "6"), early)
        self.finish_numbered_phase(session_dir, started_at + 20, "--phase-id", "6")
        self.assertEqual(saved("6").end, pass_recorder.iso_time(started_at + 20))
        self.assertEqual(work_folder("6", started_at + 25), early)
        self.assertEqual(saved("6").end, pass_recorder.iso_time(started_at + 20))
        self.start_numbered_phase(session_dir, "6", started_at + 30)
        self.assertEqual((saved("6").start, saved("6").end), (pass_recorder.iso_time(started_at + 30), ""))
        _ = self.run_command("finish-phase", "--session-dir", str(session_dir), "--phase-id", "6",
                             "--status", "stopped", at=started_at + 40)
        self.assertEqual(saved("6").end, "")
        for at in (started_at + 50, started_at + 60):
            _ = self.run_command("drop-phase", "--session-dir", str(session_dir), "--phase-id", "6",
                                 "--reason", "No work remains", at=at)
            self.assertEqual(saved("6").end, pass_recorder.iso_time(started_at + 50))
        refused = self.run_failing_command("start-phase", "--session-dir", str(session_dir), "--phase-id", "l9",
                                           "--phase-title", "Work", "--item", "9", at=started_at + 70)
        self.assertIn("is not a List item name", refused.stderr)

    def test_finish_phase_naming_a_phase_that_is_not_open_is_refused(self) -> None:
        started_at = 42_000
        session_dir = self.start_run("finish-unknown-phase", started_at)
        self.start_numbered_phase(session_dir, "6", started_at + 10)
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            self.finish_numbered_phase(session_dir, started_at + 20, "--phase-id", "7")
        self.assertIn("Phase 7 is not open; open phases: 6", cast(str, raised.exception.stderr))
        self.assertEqual(self.open_phase_ids(session_dir), ["6"])

        before = self.read_events(session_dir.name)
        for phase, reason, message in (
                ("7", "No work remains", "no open or finished instance"),
                ("6", "   ", "--reason is empty")):
            with self.subTest(phase=phase, reason=reason):
                result = self.run_failing_command("drop-phase", "--session-dir", str(session_dir),
                                                  "--phase-id", phase, "--reason", reason, at=started_at + 25)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(len(result.stderr.strip().splitlines()), 1)
                self.assertIn(message, result.stderr)
                self.assertEqual(self.read_events(session_dir.name), before)

        self.start_slot_pass(session_dir, "impl", "impl", started_at + 30)
        self.team_slot = ""
        _ = self.run_command("drop-phase", "--session-dir", str(session_dir), "--phase-id", "6",
                             "--reason", "The user removed this task", at=started_at + 40)
        finished = self.phase_events(session_dir.name, "phase_finished")[-1]
        dropped = self.phase_events(session_dir.name, "phase_dropped")[-1]
        self.assertEqual(finished["status"], "stopped")
        self.assertEqual((dropped["phase_id"], dropped["phase_instance_id"], dropped["reason"]),
                         ("6", finished["phase_instance_id"], "The user removed this task"))
        self.assertEqual(self.pass_slots(session_dir)["impl"]["status"], "interrupted")
        before = self.read_events(session_dir.name)
        _ = self.run_command("drop-phase", "--session-dir", str(session_dir), "--phase-id", "6",
                             "--reason", "The user removed this task", at=started_at + 50)
        self.assertEqual(self.read_events(session_dir.name), before)
        _ = self.run_command("drop-phase", "--session-dir", str(session_dir), "--phase-id", "6",
                             "--reason", "The plan no longer needs this task", at=started_at + 60)
        self.assertEqual(self.read_events(session_dir.name)[:-1], before)
        self.assertEqual(self.read_events(session_dir.name)[-1]["reason"], "The plan no longer needs this task")
        self.assertEqual(len(self.phase_events(session_dir.name, "phase_finished")), 1)

        self.start_numbered_phase(session_dir, "7", started_at + 70)
        self.finish_numbered_phase(session_dir, started_at + 80, "--phase-id", "7")
        before = self.read_events(session_dir.name)
        result = self.run_failing_command("drop-phase", "--session-dir", str(session_dir), "--phase-id", "7",
                                          "--reason", "No work remains", at=started_at + 90)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(result.stderr.strip().splitlines()), 1)
        self.assertIn("the newest instance completed", result.stderr)
        self.assertEqual(self.read_events(session_dir.name), before)

        self.start_numbered_phase(session_dir, "8", started_at + 100)
        _ = self.run_command("finish-phase", "--session-dir", str(session_dir), "--phase-id", "8",
                             "--status", "stopped", at=started_at + 110)
        before = self.read_events(session_dir.name)
        _ = self.run_command("drop-phase", "--session-dir", str(session_dir), "--phase-id", "8",
                             "--reason", "The user removed the stopped task", at=started_at + 120)
        self.assertEqual(self.read_events(session_dir.name)[:-1], before)
        self.assertEqual(self.read_events(session_dir.name)[-1]["phase_instance_id"], before[-1]["phase_instance_id"])

        session_dir = self.start_run("drop-cleanup", started_at, staff_owned=True)
        owner = staff.by_current_session(fixture_runtime_id("main-drop-cleanup"))
        assert owner is not None
        worker = fixture_worker("drop-impl", owner.id, runtime_id=fixture_runtime_id("drop-impl"))
        self.start_numbered_phase(session_dir, "9", started_at + 130)
        self.start_slot_pass(session_dir, "impl", "impl", started_at + 140, "gpt-called", 0,
                             "--worker-id", worker.id, worker_name=worker.name)
        self.team_slot = ""
        append = cast(Callable[[dict[str, object], dict[str, object]], None], vars(progress_history)["_append_event"])

        def fail_drop(state: dict[str, object], event: dict[str, object]) -> None:
            if event.get("event_type") == "phase_dropped":
                raise OSError("The drop append failed")
            append(state, event)

        def close_workers(passes: progress_history.InterruptedWorkerPasses) -> None:
            with (session_dir / ".progress_history.lock").open("a+") as lock:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            self.assertEqual(passes.worker_ids, (worker.id,))

        with (patch.object(progress_history, "_append_event", side_effect=fail_drop),
              patch.object(progress_history, "_close_interrupted_workers", side_effect=close_workers) as cleanup):
            with self.assertRaisesRegex(OSError, "The drop append failed"):
                _ = self.run_command("drop-phase", "--session-dir", str(session_dir), "--phase-id", "9",
                                     "--reason", "The user removed this task", at=started_at + 150)
        cleanup.assert_called_once()
        self.assertEqual(self.pass_slots(session_dir)["impl"]["status"], "interrupted")
        self.assertEqual(self.phase_events(session_dir.name, "phase_finished")[-1]["phase_id"], "9")
        self.assertNotIn("9", [event["phase_id"] for event in self.phase_events(session_dir.name, "phase_dropped")])
        before = self.read_events(session_dir.name)
        _ = self.run_command("drop-phase", "--session-dir", str(session_dir), "--phase-id", "9",
                             "--reason", "The user removed this task", at=started_at + 160)
        self.assertEqual(self.read_events(session_dir.name)[:-1], before)
        self.assertEqual(self.read_events(session_dir.name)[-1]["phase_id"], "9")
        self.assertEqual(self.read_events(session_dir.name)[-1]["phase_instance_id"], before[-1]["phase_instance_id"])

    def launch_probe(
        self, session_dir: Path, *extra: str, kind: str = "impl", at: int = 42_530,
    ) -> subprocess.CompletedProcess[str]:
        # Deliberately bypass valid_launch_arguments: these cases exercise the launch boundary.
        return self.run_failing_command(
            "start-pass", "--session-dir", str(session_dir), "--pass-kind", kind,
            "--activity", "probe launch identity", "--called-task", "direct.implementation",
            "--called-family", "codex", "--called-model", "fixture-model", *extra,
            at=at, complete_launch=False,
        )

    def assert_launch_refused(
        self, session_dir: Path, result: subprocess.CompletedProcess[str], *,
        phase_id: str, prompt_file: str = "", kind: str = "impl",
    ) -> None:
        self.assertNotEqual(result.returncode, 0)
        history = self.history_dir / "runs" / f"{session_dir.name}.jsonl"
        records = [cast(dict[str, object], json.loads(line)) for line in history.read_text().splitlines()]
        refused = [row for row in records if row["event_type"] == "launch_refused"]
        self.assertTrue(refused, result.stderr)
        event = refused[-1]
        self.assertTrue(event["reason"])
        self.assertEqual(event["pass_kind"], kind)
        self.assertEqual(event["phase_id"], phase_id)
        self.assertEqual(event["prompt_file"], prompt_file)
        self.assertFalse(any(row["event_type"] == "pass_started" for row in records))

    def test_pass_recorder_refuses_an_enrolled_owner_before_it_creates_the_run(self) -> None:
        doc = self.root / "production-live.md"
        _ = doc.write_text("- **Merge checkout:** `/fixture/main`\n", encoding="utf-8")
        owner = fixture_member("showrunner", name="enrolled-recorder", doc=staff.LiveDoc(remote.local_machine(), doc))
        run = self.root / "enrolled-run"
        _ = staff.set_run(owner.id, staff.OpenRun(run))
        commands = (
            ("check-launch", "--pass-kind", "review", "--phase-id", "3"),
            ("start-pass", "--pass-kind", "review", "--phase-id", "3", "--activity", "review",
             "--called-task", "direct.review", "--called-family", "codex", "--called-model", "fixture"),
            ("finish-pass", "--status", "completed"),
        )
        for command, *arguments in commands:
            with self.subTest(command=command):
                result = self.run_failing_command(command, "--session-dir", str(run), *arguments,
                                                  at=42_530, complete_launch=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("enrolled showrunners must use the assigned review launcher", result.stderr)
                self.assertFalse(run.exists())

    def test_pass_recorder_checks_run_admission_before_starting_a_pass(self) -> None:
        cases = (
            ("ended", {"status": "completed", "finished_at": 42_520}, "the run has ended dispatch admission"),
            ("helper", {unit_runs.PRIVATE_HELPER_SLOT: "review"}, "only review can dispatch in this private helper run"),
        )
        for name, fields, message in cases:
            with self.subTest(run=name):
                run = self.start_run(name, 42_500)
                self.start_phase(run, 42_510)
                path = pass_recorder.state_path(run)
                _ = path.write_text(json.dumps({**self.read_state(run), **fields}), encoding="utf-8")
                before = path.read_bytes()
                self.team_slot = "impl"
                result = self.launch_probe(run, "--phase-id", "3")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(self.pass_events(name, "pass_started"), [])

    def test_pass_recorder_retains_replaced_passes_with_pending_completion(self) -> None:
        run = self.start_run("replaced-pass", 42_500)
        self.start_phase(run, 42_510)
        self.start_slot_pass(run, "review", "review", 42_520)
        first = self.pass_slots(run)["review"]
        instance = cast(str, first["instance_id"])
        delivery = progress_history.DispatchDelivery(
            line="Review the change", completion_id="fixture-completion", reply_file="reply.txt")
        progress_history.save_dispatch_delivery(run, instance, delivery)
        self.start_slot_pass(run, "review", "impl", 42_530)
        self.assertNotEqual(self.pass_slots(run)["review"]["instance_id"], instance)
        retained = progress_history.pass_for_finalization(run, instance)
        self.assertEqual(retained["instance_id"], instance)
        self.assertEqual(progress_history.dispatch_delivery(retained), delivery)

    def test_launch_without_an_explicit_phase_records_a_refusal(self) -> None:
        for phase_open in (False, True):
            with self.subTest(phase_open=phase_open):
                session = self.start_run(f"launch-missing-phase-{phase_open}", 42_500)
                if phase_open:
                    self.start_phase(session, 42_510)
                result = self.launch_probe(session)
                self.assert_launch_refused(session, result, phase_id="")
                self.assertIn("phase", result.stderr.lower())

    def test_launch_into_a_closed_phase_records_a_refusal(self) -> None:
        session = self.start_run("launch-stale-phase", 42_500)
        self.start_numbered_phase(session, "13", 42_510)
        self.finish_numbered_phase(session, 42_520, "--phase-id", "13")
        self.start_numbered_phase(session, "16", 42_525)
        result = self.launch_probe(session, "--phase-id", "13")
        self.assert_launch_refused(session, result, phase_id="13")
        self.assertIn("Phase 13 is not open", result.stderr)

    def test_as_built_launch_does_not_authorize_a_closed_numbered_phase(self) -> None:
        session = self.start_run("launch-after-plan", 42_500)
        self.start_numbered_phase(session, "13", 42_510)
        self.finish_numbered_phase(session, 42_520, "--phase-id", "13")

        closed = self.launch_probe(session, "--phase-id", "13")
        self.assert_launch_refused(session, closed, phase_id="13")
        self.assertIn("Phase 13 is not open; open phases: none", closed.stderr)
        as_built = self.launch_probe(session, "--phase-id", "as-built", at=42_540)
        self.assertEqual(as_built.returncode, 0, as_built.stderr)

    def test_as_built_recorder_refuses_a_finished_run(self) -> None:
        session = self.start_run("as-built-finished", 42_500, unit_owned=True)
        self.start_numbered_phase(session, "13", 42_510)
        _ = self.run_command("finish-run", "--session-dir", str(session), "--status", "completed", at=42_520)
        for command in ("check-launch", "start-pass"):
            with self.subTest(command=command):
                result = (self.launch_probe(session, "--phase-id", "as-built") if command == "start-pass"
                          else self.run_failing_command("check-launch", "--session-dir", str(session),
                                                        "--pass-kind", "impl", "--phase-id", "as-built", at=42_525))
                self.assert_launch_refused(session, result, phase_id="as-built")
                self.assertIn("Run as-built requires an open run.", result.stderr)

    def test_start_phase_refuses_while_an_as_built_pass_is_active(self) -> None:
        session = self.start_run("start-phase-during-as-built", 42_500, unit_owned=True)
        self.start_numbered_phase(session, "13", 42_510)
        self.finish_numbered_phase(session, 42_520, "--phase-id", "13")
        launched = self.launch_probe(session, "--phase-id", "as-built")
        self.assertEqual(launched.returncode, 0, launched.stderr)
        before = self.read_state(session)
        events = self.read_events(session.name)

        result = self.run_failing_command("start-phase", "--session-dir", str(session),
                                          "--phase-id", "16", "--phase-title", "Next phase", at=42_540)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Finish the as-built pass first.", result.stderr)
        self.assertEqual(self.read_state(session), before)
        self.assertEqual(self.read_events(session.name), events)
        _ = self.run_command("finish-pass", "--session-dir", str(session), "--status", "completed", at=42_550)
        self.start_numbered_phase(session, "16", 42_560)
        self.assertEqual(self.open_phase_ids(session), ["16"])

    def test_launch_refuses_each_stale_prompt_identity(self) -> None:
        for index, line in enumerate((
            "Phase 4 — Retry handling", "Phase 3 — Old title",
        )):
            with self.subTest(line=line):
                session = self.start_run(f"launch-stale-prompt-{index}", 42_500)
                self.start_phase(session, 42_510)
                prompt = self.root / f"stale-{index}.md"
                _ = prompt.write_text(f"Work Specification\n{line}\nFix the retry.\n")
                result = self.launch_probe(session, "--phase-id", "3", "--prompt-file", str(prompt))
                self.assert_launch_refused(session, result, phase_id="3", prompt_file=str(prompt))
                self.assertIn("prompt", result.stderr.lower())

    def test_only_the_first_phase_identity_line_checks_the_prompt(self) -> None:
        session = self.start_run("prompt-later-phase-content", 42_500)
        self.start_phase(session, 42_510)
        prompt = self.root / "prompt-with-follow-up.md"
        _ = prompt.write_text(
            "Work Specification\nPhase 3 — Retry handling\n"
            + "Follow-up Work Orders:\nPhase 4 — Other work\n")
        result = self.launch_probe(session, "--phase-id", "3", "--prompt-file", str(prompt))
        self.assertEqual(result.returncode, 0, result.stderr)
        started, = self.pass_events(session.name, "pass_started")
        check = cast(dict[str, object], started["launch_check"])
        self.assertEqual(check["prompt_phase_line"], "matched")
        self.assertEqual(check["phase_id"], "3")


    def test_matching_and_absent_prompt_phase_lines_both_record_the_launch_check(self) -> None:
        for label, text, expected in (
            ("matched", "Work Specification\nPhase 3 — Retry handling\nWrite the retry.\n", "matched"),
            ("absent", "Write the retry.\n", "absent"),
        ):
            with self.subTest(label=label):
                session = self.start_run(f"launch-{label}", 42_500)
                self.start_phase(session, 42_510)
                prompt = self.root / f"{label}.md"
                _ = prompt.write_text(text)
                result = self.launch_probe(session, "--phase-id", "3", "--prompt-file", str(prompt))
                self.assertEqual(result.returncode, 0, result.stderr)
                started, = self.pass_events(session.name, "pass_started")
                check = cast(dict[str, object], started["launch_check"])
                self.assertEqual(check["phase_id"], "3")
                self.assertEqual(check["phase_title"], "Retry handling")
                self.assertEqual(check["prompt_phase_line"], expected)
                self.assertIn("fix_cause", check)

    def test_fix_launch_without_a_ledger_round_or_cause_records_a_refusal(self) -> None:
        session = self.start_run("launch-no-fix-cause", 42_500)
        self.start_phase(session, 42_510)
        result = self.launch_probe(session, "--phase-id", "3", kind="fix")
        self.assert_launch_refused(session, result, phase_id="3", kind="fix")
        self.assertIn("--fix-cause", result.stderr)

    def test_fix_launch_with_a_failed_gate_cause_keeps_its_evidence(self) -> None:
        session = self.start_run("launch-explicit-fix-cause", 42_500)
        self.start_phase(session, 42_510)
        result = self.launch_probe(session, "--phase-id", "3", "--fix-cause",
                                   "retry tests fail after integration", kind="fix")
        self.assertEqual(result.returncode, 0, result.stderr)
        started, = self.pass_events(session.name, "pass_started")
        check = cast(dict[str, object], started["launch_check"])
        self.assertEqual(check["fix_cause"], "retry tests fail after integration")

    def test_fix_launch_uses_the_named_phases_in_flight_ledger_round(self) -> None:
        self.write_full_config()
        session = self.start_run("launch-ledger-cause", 42_500)
        self.start_phase(session, 42_510)
        finding = self.run_findings(session, "open", "--severity", "blocker", "--title", "retry",
                                    "--caught-by", "worker", at=42_515)
        _ = self.run_findings(session, "dispatch", "--covers", finding, at=42_520)
        result = self.launch_probe(session, "--phase-id", "3", kind="fix")
        self.assertEqual(result.returncode, 0, result.stderr)
        started, = self.pass_events(session.name, "pass_started")
        check = cast(dict[str, object], started["launch_check"])
        cause = cast(dict[str, object], check["fix_cause"])
        self.assertEqual(cause["round"], 1)
        self.assertEqual(cause["covered"], [finding])

    def test_another_open_phases_ledger_does_not_authorize_a_fix_launch(self) -> None:
        self.write_full_config()
        session = self.start_run("launch-other-ledger", 42_500)
        self.start_phase(session, 42_510)
        finding = self.run_findings(session, "open", "--severity", "blocker", "--title", "retry",
                                    "--caught-by", "worker", at=42_515)
        _ = self.run_findings(session, "dispatch", "--covers", finding, at=42_520)
        self.start_numbered_phase(session, "4", 42_525)
        result = self.launch_probe(session, "--phase-id", "4", kind="fix")
        self.assert_launch_refused(session, result, phase_id="4", kind="fix")

    def test_a_pass_naming_an_older_open_phase_is_stamped_with_it(self) -> None:
        started_at = 42_500
        session_dir = self.start_run("pass-names-phase", started_at)
        self.start_numbered_phase(session_dir, "15", started_at + 10)
        older = recorder_state.open_phases(self.read_state(session_dir))[-1]
        self.start_numbered_phase(session_dir, "16", started_at + 20)
        self.start_slot_pass(session_dir, "impl", "impl", started_at + 30, "gpt-called", 0, "--phase-id", "15")
        self.team_slot = ""
        self.start_slot_pass(session_dir, "test", "test", started_at + 40, "gpt-called", 0, "--phase-id", "16")
        self.team_slot = ""
        slots = self.pass_slots(session_dir)
        self.assertEqual(cast(dict[str, object], slots["impl"]["phase"])["instance_id"], older["instance_id"])
        current = recorder_state.open_phases(self.read_state(session_dir))[-1]
        self.assertEqual(cast(dict[str, object], slots["test"]["phase"])["instance_id"], current["instance_id"])
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            self.start_slot_pass(session_dir, "fix", "fix", started_at + 50, "gpt-called", 0, "--phase-id", "7")
        self.assertIn("Phase 7 is not open; open phases: 15, 16", cast(str, raised.exception.stderr))

    def test_a_pass_naming_a_finished_phase_names_the_plan_review_order(self) -> None:
        # A plan review launched after its phase's finish-phase is refused; the refusal says why.
        started_at = 42_600
        session_dir = self.start_run("pass-after-finish", started_at)
        self.start_numbered_phase(session_dir, "13", started_at + 10)
        self.start_numbered_phase(session_dir, "16", started_at + 20)
        self.finish_numbered_phase(session_dir, started_at + 30, "--phase-id", "13")
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            self.start_slot_pass(session_dir, "review", "review", started_at + 40, "gpt-called", 0, "--phase-id", "13")
        stderr = cast(str, raised.exception.stderr)
        self.assertIn("Phase 13 is not open; open phases: 16", stderr)
        self.assertIn("run its plan review before its finish-phase", stderr)

    def test_back_filling_an_earlier_phase_leaves_the_open_phase_unchanged(self) -> None:
        started_at = 43_000
        session_dir = self.start_run("back-filled-phase", started_at)
        self.start_numbered_phase(session_dir, "6", started_at + 10)
        self.start_slot_pass(session_dir, "impl", "impl", started_at + 20)
        self.team_slot = ""
        phase_six = recorder_state.open_phases(self.read_state(session_dir))[-1]

        def moment(offset: int) -> str:
            return datetime.fromtimestamp(started_at + offset, UTC).isoformat()

        self.start_numbered_phase(
            session_dir, "18", started_at + 500, "--started-at", moment(30)
        )
        self.finish_numbered_phase(
            session_dir, started_at + 510, "--phase-id", "18", "--finished-at", moment(70)
        )

        state = self.read_state(session_dir)
        self.assertEqual(state["open_phases"], [phase_six])
        self.assertEqual(self.pass_slots(session_dir)["impl"]["status"], "active")
        started = self.phase_events("back-filled-phase", "phase_started")[-1]
        finished = self.phase_events("back-filled-phase", "phase_finished")[-1]
        self.assertEqual(
            (started.get("phase_id"), started.get("timestamp_epoch"), started.get("backfilled")),
            ("18", float(started_at + 30), True),
        )
        self.assertEqual(
            (finished.get("phase_id"), finished.get("phase_elapsed_seconds"), finished.get("backfilled")),
            ("18", 40, True),
        )
        trial = self.run_command(
            "review-trial", "--session-dir", str(session_dir), "--phase-id", "18",
            at=started_at + 520,
        )
        self.assertTrue(trial.startswith("review trial: ux 0 findings, code 0 findings"))

    def test_a_back_fill_time_in_the_future_or_before_its_start_is_refused(self) -> None:
        started_at = 44_000
        session_dir = self.start_run("bad-back-fill", started_at)

        def moment(offset: int) -> str:
            return datetime.fromtimestamp(started_at + offset, UTC).isoformat()

        with self.assertRaises(subprocess.CalledProcessError) as future:
            self.start_numbered_phase(
                session_dir, "18", started_at + 10, "--started-at", moment(60)
            )
        self.assertIn("--started-at", cast(str, future.exception.stderr))
        self.start_numbered_phase(session_dir, "18", started_at + 100, "--started-at", moment(50))
        with self.assertRaises(subprocess.CalledProcessError) as early:
            self.finish_numbered_phase(
                session_dir, started_at + 110, "--phase-id", "18", "--finished-at", moment(40)
            )
        self.assertIn("--finished-at is before Phase 18 started", cast(str, early.exception.stderr))

    def test_finish_run_closes_every_open_phase(self) -> None:
        started_at = 45_000
        session_dir = self.start_run("finish-run-open-phases", started_at)
        self.start_numbered_phase(session_dir, "6", started_at + 10)
        self.start_numbered_phase(session_dir, "18", started_at + 20)
        _ = self.run_command(
            "finish-run", "--session-dir", str(session_dir), "--status", "completed",
            at=started_at + 30,
        )
        finished = self.phase_events("finish-run-open-phases", "phase_finished")
        self.assertEqual([event.get("phase_id") for event in finished], ["18", "6"])
        self.assertEqual(self.read_state(session_dir)["open_phases"], [])

    def test_finish_run_interrupts_the_active_as_built_pass(self) -> None:
        session = self.start_run("finish-run-as-built", 45_000, unit_owned=True)
        self.start_numbered_phase(session, "6", 45_010)
        self.finish_numbered_phase(session, 45_020, "--phase-id", "6")
        owner = unit_runs.run_owner(self.read_state(session), staff.initial_snapshot())
        assert isinstance(owner, staff.StaffRow)
        worker = fixture_worker("writer", owner.id)
        _ = self.run_command("start-pass", "--session-dir", str(session), "--pass-kind", "impl",
                             "--activity", "Write as-built documentation", "--called-task", "direct.implementation",
                             "--called-family", "codex", "--called-model", "fixture-model",
                             "--phase-id", "as-built", "--worker-id", worker.id, at=45_030)
        with (patch.object(worker_panes, "observe_worker", return_value=worker_panes.ClosedWorker(worker)),
              patch.object(worker_panes, "close", return_value=worker_panes.Closed()) as close):
            _ = self.run_command("finish-run", "--session-dir", str(session), "--status", "completed", at=45_040)

        close.assert_called_once_with(owner.id, staff.WorkerName.parse(worker.name), lock=ANY)
        self.assertIsNone(unit_runs.open_run(owner.current_session))
        finished, = self.pass_events(session.name, "pass_finished")
        self.assertEqual((finished["phase_id"], finished["status"]), ("as-built", "interrupted"))
        self.assertEqual([event["phase_id"] for event in self.phase_events(session.name, "phase_finished")], ["6"])
        self.assertEqual(self.read_events(session.name)[-1]["event_type"], "run_finished")




class PhaseCountTests(unittest.TestCase):
    """A plan's phase headings take three forms; all three must be counted.

    Counting only the `· status:` forms silently drops every shrunk phase,
    which under-reported a 68%-complete plan as 36%.
    """

    root: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {"UNIT_SYNC_WRITES": "0"}))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _count(self, body: str, phase_percent: int = 0) -> dict[str, object]:
        plan = self.root / "plan.md"
        _ = plan.write_text(body, encoding="utf-8")
        environment = dict(os.environ, HOME=str(self.root))
        completed = invoke_recorder(
            ["phase-count", "--plan-doc", str(plan), "--phase-percent", str(phase_percent)],
            environment, Path.cwd(), check=True)
        return cast("dict[str, object]", json.loads(completed.stdout))

    def test_counts_all_three_heading_forms(self) -> None:
        counts = self._count(
            "### Phase 1 — Shrunk archive form (`bbac234`)\n"
            + "\n"
            + "### Phase 2 — Another shrunk one (`8c5053a`)\n"
            + "\n"
            + "### Phase 3 — Completed, not yet shrunk  · status: done\n"
            + "\n"
            + "### Phase 4 — Live work  · status: todo\n"
        )
        self.assertEqual(counts["done"], 3)
        self.assertEqual(counts["todo"], 1)
        self.assertEqual(counts["total"], 4)

    def test_review_section_heading_is_not_a_phase(self) -> None:
        counts = self._count(
            "### Phase 1 — Real phase  · status: done\n"
            + "\n"
            + "### Phase 1 Review\n"
            + "\n"
            + "### Phase 2 — Real phase  · status: todo\n"
        )
        self.assertEqual(counts["total"], 2)
        self.assertEqual(counts["done"], 1)
        self.assertEqual(counts["todo"], 1)

    def test_repeated_identifier_counts_once(self) -> None:
        counts = self._count(
            "### Phase 7 — First mention  · status: done\n"
            + "\n"
            + "#### Phase 7 — Same id again  · status: done\n"
        )
        self.assertEqual(counts["total"], 1)
        self.assertEqual(counts["duplicate_ids"], ["7"])

    def test_letter_suffixed_identifier_is_counted(self) -> None:
        counts = self._count(
            "### Phase 4 — Plain  · status: done\n"
            + "\n"
            + "### Phase 4b — Suffixed legacy id  · status: todo\n"
        )
        self.assertEqual(counts["total"], 2)
        self.assertEqual(counts["todo"], 1)

    def test_project_percent_credits_the_phase_in_flight(self) -> None:
        body = (
            "".join(
                f"### Phase {index} — Done  · status: done\n\n" for index in range(1, 4)
            )
            + "### Phase 4 — Live  · status: todo\n"
        )
        self.assertEqual(self._count(body, 0)["project_percent"], 75)
        self.assertEqual(self._count(body, 100)["project_percent"], 100)
        self.assertEqual(self._count(body, 50)["project_percent"], 88)

    def test_plan_without_phase_headings_is_unavailable(self) -> None:
        counts = self._count("# A document with no phases\n")
        self.assertIs(counts["available"], False)
        self.assertIsNone(counts["project_percent"])


class PublicPhaseHelperTests(unittest.TestCase):
    root: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {"UNIT_SYNC_WRITES": "0"}))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        _ = fixture_member("showrunner", name="phase-helper")

    def test_a_reply_file_that_names_no_file_reads_as_no_reply_file(self) -> None:
        # List 2966: a held reviewer pass recorded "." from Path(""). Path(".").with_name raised in each capacity
        # stop, so the stop repeated every few minutes and the pane stayed open.
        instance = "stopped-pass"
        run = self.root / "run"
        run.mkdir()
        for recorded, expected in ((".", ""), ("", ""), ("/run/review.md", "/run/review.md")):
            with self.subTest(recorded=recorded):
                passed: dict[str, object] = {"instance_id": instance, "delivery": {"reply_file": recorded}}
                self.assertEqual(pass_recorder.dispatch_delivery(passed).reply_file, expected)
                for notices in ({}, {instance: {"receipt": {"reply_file": recorded}}}):
                    _ = (run / unit_runs.STATE_FILE).write_text(json.dumps({"stopped_pass_notices": notices}))
                    self.assertEqual(progress_history.stopped_pass_receipt(run, passed).reply_file, expected)

    def test_plan_phases_classifies_and_cleans_every_heading_form(self) -> None:
        plan = self.root / "plan.md"
        cases = [
            (identifier, " — ", "", True)
            for identifier in ("1", "4b", "44al", "14.5", "D0a", "N4", "N4b", "N15", "S1", "M3")
        ]
        cases.extend((
            ("P114", ": ", "", False),
            ("3", ": ", "", False),
            ("1", " – ", "", True),
            ("1", " - ", "", True),
            ("1", " ", "  · status: todo", False),
            ("1", ": ", "  · status: todo", False),
            ("1", ": ", "  · status: done", True),
        ))
        for identifier, separator, status, done in cases:
            with self.subTest(identifier=identifier, separator=separator, status=status):
                _ = plan.write_text(
                    "\n".join(
                        (
                            f"### Phase {identifier}{separator}First delivery (`abc1234`){status}",
                            "",
                            "### Phase 2 — Finished delivery  · status: done",
                            "",
                            "#### Phase 2 — Duplicate is ignored  · status: done",
                            "",
                            "### Phase 12 Review",
                            "",
                            "### Phase 5 — Live delivery  · status: todo",
                            f"**Depends on:** {identifier}, 2, N, Review",
                            "",
                            "### Phase N — Template",
                            "",
                            "### Phase Review — Notes",
                            "",
                        )
                    ),
                    encoding="utf-8",
                )

                phases, duplicates, unknown_statuses = plan_history.plan_phase_details(plan)
                self.assertEqual(phases, [
                    {"id": identifier, "title": "First delivery", "done": done},
                    {"id": "2", "title": "Finished delivery", "done": True},
                    {"id": "5", "title": "Live delivery", "done": False, "depends_on": (identifier, "2")},
                ])
                self.assertEqual(duplicates, ["2"])
                self.assertEqual(unknown_statuses, [])

        status_cases = (
            ("done", True), ("complete", True), ("implemented", True), ("built", True),
            ("merged", True), ("closed", True), ("dropped", True), ("replaced", True),
            ("superseded", True), ("folded", True), ("absorbed", True), ("moved", True),
            ("todo", False), ("open", False), ("planned", False), ("in progress", False),
            ("not started", False), ("stopped", False), ("parked", False),
        )
        for word, done in status_cases:
            separator = ": " if done else " — "
            for prefix in (" · STATUS: ", "\n**STATUS:** "):
                with self.subTest(word=word, prefix=prefix):
                    _ = plan.write_text(
                        f"### Phase 8{separator}Title{prefix}{word.upper()} 2026-11-02\n", encoding="utf-8",
                    )
                    self.assertEqual(plan_history.plan_phase_details(plan), (
                        [{"id": "8", "title": "Title", "done": done}], [], [],
                    ))

        status_sources: tuple[tuple[str, str, str, bool, tuple[str, ...]], ...] = (
            ("heading first", " — ", " · status: parked\n**Status:** done", False, ()),
            ("first body line", " — ", "\n**Status:** open\n**Status:** done", False, ()),
            ("body after fence", " — ", "\n~~~md\n## Example\n**Status:** done\n~~~\n**Status:** open", False, ()),
            ("body only in fence", " — ", "\n```\n**Status:** parked\n```", True, ()),
            ("unknown heading", " — ", " · status: paused\n**Status:** done", False, ("paused",)),
            ("unknown body", " — ", "\n**Status:** paused yesterday", False, ("paused",)),
            ("appendix", ": ", "\n## Appendix\n**Status:** done", False, ()),
            ("peer heading", ": ", "\n### Appendix\n**Status:** done", False, ()),
            ("dash underline", ": ", "\n\nAppendix\n--------\n**Status:** done", False, ()),
            ("equals underline", ": ", "\n\nAppendix\n========\n**Status:** done", False, ()),
            ("underline in fence", ": ", "\n```md\nAppendix\n--------\n```\n**Status:** done", True, ()),
            ("child heading", ": ", "\n#### Delivery\n**Status:** done", True, ()),
        )
        for label, separator, status, done, unknown in status_sources:
            with self.subTest(case=label):
                _ = plan.write_text(f"### Phase 8{separator}Title{status}\n", encoding="utf-8")
                self.assertEqual(plan_history.plan_phase_details(plan), (
                    [{"id": "8", "title": "Title", "done": done}], [],
                    [plan_history.UnknownPhaseStatus("8", word) for word in unknown],
                ))

        dependencies = (
            ("5p2", "5p12", "Phase 5p2"),
            ("1", "2", "Phase 1 (verified with Python 3.13rc1)"),
        )
        for parent, child, reference in dependencies:
            with self.subTest(dependency=reference):
                _ = plan.write_text(
                    f"### Phase {parent}: Prepare the input\n**Status:** implemented\n\n"
                    + f"### Phase {child}: Use the input\n**Depends on:** {reference}\n", encoding="utf-8",
                )
                self.assertEqual(plan_history.plan_phases(plan), [
                    {"id": parent, "title": "Prepare the input", "done": True},
                    {"id": child, "title": "Use the input", "done": False, "depends_on": (parent,)},
                ])

    def test_plan_phases_skips_fenced_headings(self) -> None:
        plan = self.root / "plan.md"
        for fence, heading in (("```", "### Phase 3: Example"), ("~~~", "### Phase 3 — Example")):
            with self.subTest(fence=fence, heading=heading):
                _ = plan.write_text(
                    f"{fence}markdown\n{heading}\n{fence}\n\n### Phase 3 — Actual work · status: todo\n",
                    encoding="utf-8",
                )
                self.assertEqual(plan_history.plan_phase_details(plan), (
                    [{"id": "3", "title": "Actual work", "done": False}], [], [],
                ))

    def test_plan_phases_preserves_headings_and_fields_around_fences(self) -> None:
        plan = self.root / "plan.md"
        fields = "**Waits for:** Fixture input\n**Depends on:** Phase 1\n"
        cases = (
            ("list item", "- ~~~sh\n  echo example\n  ~~~\n\n", fields),
            ("unclosed", "```markdown\n\n", fields),
            ("fields in fence", "", f"~~~~markdown\n{fields}   ~~~~~\n"),
        )
        for name, before_heading, body in cases:
            with self.subTest(case=name):
                _ = plan.write_text(
                    "### Phase 1 — Prepare the fixture\n\n"
                    + f"{before_heading}### Phase 2: Use the fixture\n\n{body}",
                    encoding="utf-8",
                )
                self.assertEqual(plan_history.plan_phase_details(plan), ([
                    {"id": "1", "title": "Prepare the fixture", "done": True},
                    {"id": "2", "title": "Use the fixture", "done": False,
                     "waits_for": "Fixture input", "depends_on": ("1",)},
                ], [], []))

    def test_plan_phases_reads_the_hana_speed_test_plan(self) -> None:
        plan = Path(__file__).with_name("fixtures") / "tool-based-ui-build-speed-tests.md"
        phases, duplicates, unknown_statuses = plan_history.plan_phase_details(plan)
        self.assertEqual(len(phases), 133)
        by_id = {phase["id"]: phase for phase in phases}
        self.assertFalse(by_id["5p"]["done"])
        self.assertTrue(by_id["5p2"]["done"])
        self.assertFalse(by_id["108"]["done"])
        self.assertEqual(duplicates, [])
        self.assertEqual(unknown_statuses, [])

    def test_plan_phases_preserves_descriptive_parentheticals(self) -> None:
        plan = self.root / "plan.md"
        _ = plan.write_text(
            "\n".join(
                (
                    "### Phase 1 — Gradients (COLRv1 solid + linear/radial)  · status: done",
                    "### Phase 2 — Support (macOS)  · status: todo",
                    "",
                )
            ),
            encoding="utf-8",
        )

        self.assertEqual(
            [phase["title"] for phase in plan_history.plan_phases(plan)],
            ["Gradients (COLRv1 solid + linear/radial)", "Support (macOS)"],
        )

    def test_plan_phases_strips_only_commit_annotations(self) -> None:
        plan = self.root / "plan.md"
        _ = plan.write_text(
            "\n".join(
                (
                    "### Phase 1 — Title (abc1234)",
                    "### Phase 2 — Title (commit abc1234def)",
                    "",
                )
            ),
            encoding="utf-8",
        )

        self.assertEqual(
            [phase["title"] for phase in plan_history.plan_phases(plan)],
            ["Title", "Title"],
        )

    def test_eta_band_seconds_exposes_the_existing_projection_math(self) -> None:
        config = self.root / "eta-configuration"
        self.enterContext(patch.dict(os.environ, {"CONF_DIR": str(config)}))
        settings = config / "direct.conf"
        _ = write_config_fixture(settings, "plan_history.max_rate_factor=2.0\n")
        self.assertEqual(
            plan_history.eta_band_seconds(50, 100, 10.0),
            plan_history.EtaBand(remaining=100, earliest=66, latest=150),
        )
        self.assertEqual(
            plan_history.eta_band_seconds(20, 100, 100.0),
            plan_history.EtaBand(remaining=400, earliest=150, latest=900),
        )
        _ = write_config_fixture(settings, "plan_history.max_rate_factor=1.0\n")
        self.assertEqual(
            plan_history.eta_band_seconds(20, 100, 100.0),
            plan_history.EtaBand(remaining=400, earliest=400, latest=400),
        )
        _ = write_config_fixture(settings, "plan_history.max_rate_factor=0.5\n")
        self.assertIsInstance(
            plan_history.eta_band_seconds(20, 100, 100.0),
            plan_history.EtaProjectionUnavailable,
        )
        self.assertIsInstance(
            plan_history.eta_band_seconds(0, 100, 10.0),
            plan_history.EtaProjectionUnavailable,
        )

    def test_plan_runs_finds_matching_history_oldest_first(self) -> None:
        working_dir = self.root / "worktree"
        plan = working_dir / "docs" / "plan.md"
        plan.parent.mkdir(parents=True)
        _ = plan.write_text("# Plan\n", encoding="utf-8")
        runs_dir = self.root / "history" / "runs"
        runs_dir.mkdir(parents=True)

        def write_run(name: str, plan_doc: str, started_at: int) -> Path:
            path = runs_dir / f"{name}.jsonl"
            event = {
                "event_type": "run_started",
                "working_dir": str(working_dir),
                "plan_doc": plan_doc,
                "run_started_at": started_at,
            }
            _ = path.write_text(json.dumps(event) + "\n", encoding="utf-8")
            return path

        newer = write_run("alphabetically-first", str(plan), 200)
        older = write_run("alphabetically-last", "docs/plan.md", 100)
        _ = write_run("another-plan", "docs/other.md", 50)

        with patch.dict(
            os.environ,
            {"UNIT_HISTORY_DIR": str(self.root / "history")},
        ):
            self.assertEqual(plan_history.plan_runs(plan), [older, newer])

    def test_plan_runs_reads_past_a_run_of_a_retired_unit(self) -> None:
        working_dir = self.root / "worktree"
        plan = working_dir / "docs" / "plan.md"
        plan.parent.mkdir(parents=True)
        _ = plan.write_text("# Plan\n", encoding="utf-8")
        runs_dir = self.root / "history" / "runs"
        runs_dir.mkdir(parents=True)
        retired = runs_dir / "retired.jsonl"
        _ = retired.write_text(json.dumps({"event_type": "run_started", "working_dir": str(self.root / "other"),
                                           "plan_doc": "docs/other.md", "run_started_at": 50,
                                           unit_runs.OWNER_FIELD: "da82452f-3640-4dec-b6c5-0c783d77e79f"}) + "\n",
                               encoding="utf-8")
        mine = runs_dir / "mine.jsonl"
        _ = mine.write_text(json.dumps({"event_type": "run_started", "working_dir": str(working_dir),
                                        "plan_doc": "docs/plan.md", "run_started_at": 100}) + "\n", encoding="utf-8")
        with patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(self.root / "history")}):
            self.assertEqual(plan_history.plan_runs(plan, record=staff.StaffSnapshot(())), [mine])

    def test_checkpoint_readers_read_past_a_run_of_a_retired_unit(self) -> None:
        retired: dict[str, object] = {unit_runs.OWNER_FIELD: "da82452f-3640-4dec-b6c5-0c783d77e79f",
                                      "run_id": "run", "phase_id": "1"}
        checkpoint = {**retired, "event_type": "checkpoint", "checkpoint_commit": "a" * 40}
        with (patch.object(progress_history, "load_events", return_value=([checkpoint], 0)),
              patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot(()))):
            self.assertEqual(progress_history.events_for_worktrees((self.root,), frozenset({"checkpoint"})), [])
        self.assertEqual(pass_recorder.staff_directory(dict(retired), staff.StaffSnapshot(())), retired)

    def test_plan_runs_matches_a_plan_saved_under_the_former_worktree(self) -> None:
        from scripts.worktree import worktree_records

        old = self.root / "former"
        new = self.root / "current"
        former_plan = old / "docs/plan.md"
        current_plan = new / "docs/plan.md"
        current_plan.parent.mkdir(parents=True)
        _ = current_plan.write_text("# Plan\n")
        history = self.root / "run.jsonl"
        start = {"working_dir": str(old), "plan_doc": "docs/plan.md"}

        def translate(path: Path) -> Path:
            return current_plan if path == former_plan else path

        with (patch.object(worktree_records, "resolve_saved_path", side_effect=translate),
              patch.object(plan_history, "run_starts", return_value=[(history, start)])):
            self.assertEqual(plan_history.resolve_plan_path(old, "docs/plan.md"), current_plan)
            self.assertEqual(plan_history.plan_runs(current_plan, record=staff.StaffSnapshot(())), [history])
            self.assertEqual(plan_history.plan_runs(former_plan, record=staff.StaffSnapshot(())), [history])

    def test_checkpoint_readers_match_history_under_the_former_worktree(self) -> None:
        from scripts.worktree import worktree_records

        old = self.root / "former"
        new = self.root / "current"
        new.mkdir()
        fields = {"working_dir": str(old), "run_id": "run", "phase_id": "1", "phase_instance_id": "instance"}
        commit = "a" * 40
        phase: dict[str, object] = {**fields, "event_type": "phase_started"}
        checkpoint: dict[str, object] = {**fields, "event_type": "checkpoint", "checkpoint_commit": commit}

        def translate(path: Path) -> Path:
            return new if path == old else path

        with (patch.object(worktree_records, "resolve_saved_path", side_effect=translate),
              patch.object(progress_history, "load_events", return_value=([phase, checkpoint], 0))):
            events = progress_history.events_for_worktrees((new,), frozenset({"phase_started", "checkpoint"}))
            self.assertEqual(events, [{**event, "working_dir": str(new)} for event in (phase, checkpoint)])
            self.assertEqual(progress_history.resolve_checkpoint(commit, new, "1"),
                             progress_history.ResolvedCheckpointPhase(checkpoint))
        self.assertEqual(checkpoint["working_dir"], str(old))

    def test_plan_runs_ignores_project_plan_inherited_without_a_run_plan(self) -> None:
        working_dir = self.root / "worktree"
        plan = working_dir / "docs" / "plan.md"
        plan.parent.mkdir(parents=True)
        _ = plan.write_text("# Plan\n", encoding="utf-8")
        runs_dir = self.root / "history" / "runs"
        runs_dir.mkdir(parents=True)
        inherited = {
            "event_type": "run_started",
            "working_dir": str(working_dir),
            "plan_doc": "",
            "project_plan_doc": str(plan),
            "run_started_at": 100,
        }
        _ = (runs_dir / "inherited.jsonl").write_text(
            json.dumps(inherited) + "\n",
            encoding="utf-8",
        )

        with patch.dict(
            os.environ,
            {"UNIT_HISTORY_DIR": str(self.root / "history")},
        ):
            self.assertEqual(plan_history.plan_runs(plan), [])


WorkSeconds = Callable[[list[dict[str, object]], str, float, float], int]
SummaryTable = Callable[[str, dict[str, int], dict[str, int], dict[str, object], float, float, float, dict[str, object]], list[str]]
CalibrationSamples = Callable[[list[dict[str, object]]], list[dict[str, object]]]


def private(name: str) -> object:
    found = vars(pass_recorder).get(name) if hasattr(pass_recorder, name) else vars(progress_history).get(name)
    if not callable(found):
        raise AssertionError(f"progress recorder function is unavailable: {name}")
    return found


def window(kind: str, key: str, started_at: float, finished_at: float | None) -> list[dict[str, object]]:
    """A pass or activity window of phase `p`, open when `finished_at` is None."""
    id_field = f"{kind}_instance_id"
    events: list[dict[str, object]] = [
        {"phase_instance_id": "p", "event_type": f"{kind}_started", id_field: key, "timestamp_epoch": started_at}
    ]
    if finished_at is not None:
        events.append(
            {"phase_instance_id": "p", "event_type": f"{kind}_finished", id_field: key, "timestamp_epoch": finished_at}
        )
    return events


class EtaWorkClockTests(unittest.TestCase):
    """The phase clock leaves idle stretches out, and the project never lands before its phase.

    herdr-trial, 2026-10-15: a phase whose clock ran through a night quoted the next
    evening for an hour of work, and the project row arrived hours before it.
    """

    @property
    def grace(self) -> int:
        grace = vars(progress_history).get("IDLE_GRACE_SECONDS")
        if not isinstance(grace, int):
            raise AssertionError("progress recorder idle grace is unavailable")
        return grace

    def work_seconds(self, events: list[dict[str, object]], phase_instance_id: str, started_at: float, until: float) -> int:
        return cast(WorkSeconds, private("_work_seconds"))(events, phase_instance_id, started_at, until)

    def test_an_overnight_gap_between_dispatches_counts_only_the_grace(self) -> None:
        night = 10 * 3600
        events = window("pass", "a", 100, 1_100) + window("pass", "b", 1_100 + night, 2_100 + night)
        self.assertEqual(self.work_seconds(events, "p", 0, 2_100 + night), 100 + 1_000 + self.grace + 1_000)

    def test_an_open_window_counts_up_to_now(self) -> None:
        events = window("activity", "a", 0, None)
        self.assertEqual(self.work_seconds(events, "p", 0, 5 * 3600), 5 * 3600)

    def test_a_wait_after_the_last_window_counts_only_the_grace(self) -> None:
        events = window("pass", "a", 0, 600)
        self.assertEqual(self.work_seconds(events, "p", 0, 600 + 8 * 3600), 600 + self.grace)

    def test_overlapping_windows_count_once(self) -> None:
        events = window("pass", "a", 0, 1_000) + window("activity", "b", 500, 1_500)
        self.assertEqual(self.work_seconds(events, "p", 0, 1_500), 1_500)

    def test_another_phase_windows_do_not_count(self) -> None:
        events = [{**event, "phase_instance_id": "q"} for event in window("pass", "a", 0, 10_000)]
        events += window("pass", "b", 0, 600)
        self.assertEqual(self.work_seconds(events, "p", 0, 10_000), 600 + self.grace)

    def test_a_phase_with_no_windows_keeps_the_wall_clock(self) -> None:
        self.assertEqual(self.work_seconds([], "p", 1_000, 1_000 + 9 * 3600), 9 * 3600)

    def test_the_project_eta_is_unknown_without_a_plan_chain(self) -> None:
        summary_table = cast(SummaryTable, private("_summary_table"))
        # Percent arithmetic can project both clocks, but there is no plan to
        # supply the Project chain. Only the phase retains that projection.
        project = {"percent": 90, "elapsed": 10 * 3600, "unchanged": 0}
        phase = {"percent": 20, "elapsed": 3600, "unchanged": 0}
        config = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(config / "direct.conf", "plan_history.max_rate_factor=2.0\n")
        with patch.dict(os.environ, {"USER_ZONE": "UTC", "CONF_DIR": str(config)}):
            rows = [
                [cell.strip() for cell in line.strip("|").split("|")]
                for line in summary_table("7", project, phase, {}, 10.0, 0.0, 0.0, {})
                if line.startswith("| Project") or line.startswith("| Phase")
            ]
        project_row, phase_row = rows
        self.assertEqual([project_row[3], *project_row[5:]], ["—", "—", "—"])
        self.assertEqual(phase_row[3], "today 04:00")

    def test_calibration_measures_time_spent_in_work_time(self) -> None:
        calibration_samples = cast(CalibrationSamples, private("_calibration_samples"))
        night = 10 * 3600
        phase: dict[str, object] = {"phase_instance_id": "p", "phase_started_at": 0}
        events: list[dict[str, object]] = [
            *window("pass", "a", 0, 3_600),
            *window("pass", "b", 3_600 + night, 7_200 + night),
            {**phase, "event_type": "progress_reported", "timestamp_epoch": 7_000 + night, "raw_percent": 90, "percent": 90},
            {**phase, "event_type": "phase_finished", "status": "completed", "timestamp_epoch": 7_200 + night},
        ]
        sample, = calibration_samples(events)
        # Work time: 3600 + grace + 3400 of 3600 + grace + 3600. Wall time read 79%.
        expected = 100.0 * (7_000 + self.grace) / (7_200 + self.grace)
        self.assertAlmostEqual(cast(float, sample["temporal_percent"]), expected, places=3)


class LastDispatchTests(StaffTestCase):
    def dispatch_fixture(self, passes: dict[str, object]) -> tuple[Path, staff.StaffRow]:
        _, unit, _ = self.tree()
        worker = fixture_worker("dispatch-worker", unit.id)
        run = Path(os.environ["ROSTER_RUN_ROOT"]) / "dispatch-run"
        for value in passes.values() if "instance_id" not in passes else (passes,):
            if isinstance(value, dict):
                item = cast(dict[str, object], value)
                _ = item.setdefault("status", "completed")
                if item.get("worker_name") == worker.name:
                    _ = item.setdefault("worker_id", worker.id)
        self.write_json(run / unit_runs.STATE_FILE,
                        {"owner_staff_id": unit.id, "pass": passes})
        self.enterContext(patch.dict(os.environ, {"USAGE_STATE_DIR": str(self.root / "usage")}))
        return run, worker

    def test_last_dispatch_returns_the_latest_record_for_the_staff_worker(self) -> None:
        run, worker = self.dispatch_fixture({
            "impl": {"instance_id": "first", "worker_name": "former-name", "kind": "impl",
                     "started_at": 1, "phase": {"id": "3t"}},
            "test": {"instance_id": "last", "worker_name": "former-name", "kind": "test",
                     "started_at": 2, "phase": {"id": "3t"}, "paths": "/explicit/paths.txt"},
            "other": {"instance_id": "peer", "worker_name": "another-worker", "kind": "fix",
                      "started_at": 3, "phase": {"id": "4"}},
        })
        path = run / unit_runs.STATE_FILE
        state = cast(dict[str, object], json.loads(path.read_text()))
        passes = cast(dict[str, dict[str, object]], state["pass"])
        for slot in ("impl", "test"):
            passes[slot]["worker_id"] = worker.id
        self.write_json(path, state)
        _ = staff.rename(worker.id, "renamed-worker")
        before = path.read_bytes(), path.stat().st_mtime_ns
        current = staff.native_id(fixture_runtime_id("dispatch-new-session"))
        _ = staff.update_current_session(worker.id, current)
        self.assertEqual(progress_history.last_dispatch(worker.id), progress_history.RecordedDispatch(
            "test", "3t", progress_history.DispatchDetailNotRecorded.UNRECORDED, "/explicit/paths.txt", "last", "completed"))
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_last_dispatch_reports_no_dispatch_without_a_pass_or_role(self) -> None:
        run, worker = self.dispatch_fixture({})
        self.assertEqual(progress_history.last_dispatch(worker.id), progress_history.NoDispatchRecorded())
        (run / unit_runs.STATE_FILE).unlink()
        self.assertEqual(progress_history.last_dispatch(worker.id), progress_history.NoDispatchRecorded())

    def test_last_dispatch_reads_a_link_to_a_deleted_run_as_no_dispatch(self) -> None:
        run, worker = self.dispatch_fixture({})
        link = staff.record_path().parent / "dispatches" / str(worker.id)
        link.parent.mkdir(parents=True, exist_ok=True)
        deleted = run.parent / "deleted-run"
        deleted.mkdir()
        link.symlink_to(pass_recorder.state_path(deleted))
        self.assertIsInstance(progress_history.last_dispatch(worker.id), progress_history.DispatchHistoryUnknown)
        deleted.rmdir()
        self.assertEqual(progress_history.recorded_dispatch_run(worker.id),
                         progress_history.DispatchRunNotRecorded.DELETED_RUN)
        self.assertEqual(progress_history.last_dispatch(worker.id), progress_history.NoDispatchRecorded())

    def test_last_dispatch_keeps_the_role_and_id_of_a_refused_fix_after_a_completed_review(self) -> None:
        run, worker = self.dispatch_fixture({
            "review": {"instance_id": "review-pass", "worker_name": "dispatch-worker", "kind": "review",
                       "started_at": 1, "finished_at": 2, "status": "completed", "phase": {"id": "14f"}},
            "fix": {"instance_id": "refused-fix", "worker_name": "dispatch-worker", "kind": "fix",
                    "started_at": 3, "status": "refused", "phase": {"id": "14f"}},
        })
        path = run / unit_runs.STATE_FILE
        before = path.read_bytes(), path.stat().st_mtime_ns
        missing = progress_history.DispatchDetailNotRecorded.UNRECORDED
        self.assertEqual(progress_history.last_dispatch(worker.id), progress_history.RecordedDispatch(
            "fix", "14f", missing, str(run / "phases/14f/files"), "refused-fix", "refused"))
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_last_dispatch_reads_the_older_single_pass_shape(self) -> None:
        run, worker = self.dispatch_fixture({"instance_id": "old", "worker_name": "dispatch-worker",
                                             "kind": "impl", "phase": {"id": "3t"}})
        self.assertEqual(progress_history.last_dispatch(worker.id), progress_history.RecordedDispatch(
            "impl", "3t", progress_history.DispatchDetailNotRecorded.UNRECORDED,
            str(run / "phases/3t/files"), "old", "completed"))

    def test_last_dispatch_uses_the_canonical_directory_for_a_phase_with_spaces(self) -> None:
        run, worker = self.dispatch_fixture({"instance_id": "ad-hoc", "worker_name": "dispatch-worker",
                                             "kind": "fix", "phase": {"id": "ad hoc"}})
        path = phase_reservation.phase_directory(run, "ad hoc") / phase_reservation.FILES_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text("src/fix.py\n")
        dispatch = progress_history.last_dispatch(worker.id)
        self.assertIsInstance(dispatch, progress_history.RecordedDispatch)
        assert isinstance(dispatch, progress_history.RecordedDispatch)
        self.assertEqual(dispatch.paths, str(path))
        assert isinstance(dispatch.paths, str)
        self.assertEqual(Path(dispatch.paths).read_text(), "src/fix.py\n")

    def test_last_dispatch_has_no_phase_when_the_worker_has_two_phases(self) -> None:
        worker = self.dispatch_fixture({
            "impl": {"instance_id": "first", "worker_name": "dispatch-worker", "kind": "impl",
                     "started_at": 1, "phase": {"id": "3t"}},
            "test": {"instance_id": "last", "worker_name": "dispatch-worker", "kind": "test",
                     "started_at": 2, "phase": {"id": "4"}},
        })[1]
        self.assertEqual(progress_history.last_dispatch(worker.id), progress_history.RecordedDispatch(
            "test", progress_history.DispatchDetailNotRecorded.UNRECORDED,
            progress_history.DispatchDetailNotRecorded.UNRECORDED,
            progress_history.DispatchDetailNotRecorded.UNRECORDED, "last", "completed"))

    def test_last_dispatch_reads_the_review_lens_from_the_shared_role_log(self) -> None:
        from scripts.usage import agents_log

        worker = self.dispatch_fixture({"review": {
            "instance_id": "review", "worker_name": "dispatch-worker", "kind": "review", "phase": {"id": "3t"}}})[1]
        agents_log.append(worker.current_session, "review", "contract", datetime.now(UTC))
        self.assertEqual(progress_history.last_dispatch(worker.id), progress_history.RecordedDispatch(
            "review", "3t", progress_history.DispatchDetailNotRecorded.UNRECORDED,
            progress_history.DispatchDetailNotRecorded.UNRECORDED, "review", "completed"))

    def test_last_dispatch_ignores_passes_without_a_worker_id(self) -> None:
        worker = self.dispatch_fixture({
            "old": {"instance_id": "legacy", "worker_id": "", "worker_name": "dispatch-worker", "kind": "test", "started_at": 1},
            "peer": {"instance_id": "peer", "worker_id": fixture_runtime_id("another-worker"),
                     "worker_name": "dispatch-worker", "kind": "fix", "started_at": 2},
        })[1]
        self.assertEqual(progress_history.last_dispatch(worker.id), progress_history.NoDispatchRecorded())
        _ = staff.rename(worker.id, "renamed-worker")
        self.assertEqual(progress_history.last_dispatch(worker.id), progress_history.NoDispatchRecorded())

    def test_last_dispatch_finds_the_newest_open_pass_in_another_parent_run(self) -> None:
        run, worker = self.dispatch_fixture({"first": {
            "instance_id": "first", "worker_name": "dispatch-worker", "kind": "impl", "started_at": 1}})
        owner = cast(dict[str, object], json.loads((run / unit_runs.STATE_FILE).read_text()))["owner_staff_id"]
        second = run.with_name("second-run")
        self.write_json(second / unit_runs.STATE_FILE, {"owner_staff_id": owner, "pass": {
            "finished": {"instance_id": "second", "worker_id": worker.id, "kind": "review",
                         "started_at": 2, "finished_at": 4, "status": "error", "lens": "contract"},
            "open": {"instance_id": "open", "worker_id": worker.id, "kind": "fix",
                     "started_at": 5, "status": "active"}}})
        missing = progress_history.DispatchDetailNotRecorded.UNRECORDED
        self.assertEqual(progress_history.last_dispatch(worker.id), progress_history.RecordedDispatch(
            "fix", missing, missing, missing, "open", "active"))

    def test_last_dispatch_filters_another_parent_before_directory_and_history_reads(self) -> None:
        run, worker = self.dispatch_fixture({"finished": {
            "instance_id": "finished", "worker_name": "dispatch-worker", "kind": "test"}})
        parent = fixture_member("unit", name="other-parent", parent=fixture_member("showrunner", name="other-owner").id,
                                worktree=staff.PresentWorktree(remote.local_machine(), self.root))
        history = self.root / "unreadable-history.jsonl"
        _ = history.write_bytes(b"\xff\n")
        self.write_json(run.with_name("other-run") / unit_runs.STATE_FILE, {
            "owner_staff_id": parent.id, "main_agent": {"session_id": parent.current_session},
            "history_file": str(history)})
        self.write_json(run.with_name("unavailable-owner") / unit_runs.STATE_FILE, {
            "owner_staff_id": fixture_runtime_id("unavailable-dispatch-owner"), "history_file": str(history)})
        calls = self.root / "git-calls"
        _ = calls.write_text("")
        binaries = self.root / "dispatch-bin"
        binaries.mkdir()
        git = binaries / "git"
        _ = git.write_text('#!/bin/sh\nprintf "git\\n" >> "$DISPATCH_GIT_CALLS"\nexit 1\n')
        git.chmod(0o755)
        with patch.dict(os.environ, {"PATH": str(binaries), "DISPATCH_GIT_CALLS": str(calls)}):
            dispatch = progress_history.last_dispatch(worker.id)
        missing = progress_history.DispatchDetailNotRecorded.UNRECORDED
        self.assertEqual(dispatch, progress_history.RecordedDispatch("test", missing, missing, missing, "finished", "completed"))
        self.assertEqual(calls.read_text(), "")




class StaffProgressHistoryTests(StaffTestCase):
    def test_a_worker_address_uses_the_owner_of_its_own_ended_run(self) -> None:
        bind_private_run_roots(self, self.root)
        showrunner, unit, worker = self.tree()
        sessions = self.root / "session"
        folder = sessions / "models/unit"
        self.write_json(folder / unit_runs.ENDED_RUNS_DIR / "first.json", {"run_id": "first", unit_runs.OWNER_FIELD: unit.id})
        self.write_json(folder / unit_runs.STATE_FILE, {"run_id": "second", unit_runs.OWNER_FIELD: showrunner.id})
        with patch.dict(os.environ, {session_folder.ROOT_ENV: str(sessions), "UNIT_RUN_ROOT": ""}):
            self.assertEqual(progress_history._supplier_address(f"worker:first/{worker.id}"),  # pyright: ignore[reportPrivateUsage]
                             progress_history.NamedSupplier("codex:" + worker.current_session))

    def test_run_end_recovery_lists_open_runs_from_the_retained_record(self) -> None:
        run = self.root / "run"
        row = replace(fixture_member("showrunner", name="recover"), run=staff.OpenRun(run))
        recover = cast(Callable[[argparse.Namespace], None], getattr(progress_history, "_recover_run_ends"))
        for retained in (staff.StaffSnapshot((row,)), staff.StaffAbsent("no retained record")):
            with self.subTest(retained=type(retained).__name__), \
                 patch.object(staff, "local_snapshot", side_effect=[retained]), \
                 patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((row,))) as authority, \
                 patch.object(progress_history, "end_run", return_value=progress_history.RunEndSettled.OPEN) as ended:
                recover(argparse.Namespace(root=""))
            ended.assert_called_once_with(run, progress_history.RetryRunEnd.RECOVER)
            self.assertEqual(authority.call_count, int(isinstance(retained, staff.StaffAbsent)))

    def test_run_end_recovery_checks_lost_runs_in_open_and_staff_run_folders(self) -> None:
        run = self.root / "run"
        opened = replace(fixture_member("showrunner", name="recover"), run=staff.OpenRun(run))
        idle = fixture_member("showrunner", name="no-open-run")
        recover = cast(Callable[[argparse.Namespace], None], getattr(progress_history, "_recover_run_ends"))
        with (patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((opened, idle))),
              patch.object(progress_history, "end_run", return_value=progress_history.RunEndSettled.OPEN) as ended,
              patch.object(detached_runs, "recover_lost_runs") as lost):
            recover(argparse.Namespace(root=""))
        ended.assert_called_once_with(run, progress_history.RetryRunEnd.RECOVER)
        self.assertEqual([cast(Path, call.args[0]) for call in lost.call_args_list],
                         [run, unit_runs.staff_run_folder(opened.id), unit_runs.staff_run_folder(idle.id)])

    def test_selected_events_follow_staff_for_multiple_worktrees_without_parsing_other_events(self) -> None:
        owner = fixture_member("showrunner", name="records")
        first, second = self.root / "first", self.root / "second"
        row = fixture_member("unit", name="first", parent=owner.id,
                             worktree=staff.PresentWorktree(remote.local_machine(), first))
        runs = self.root / "history/runs"
        runs.mkdir(parents=True)
        events = [
            {"schema_version": 1, "event_type": "checkpoint", "owner_staff_id": row.id,
             "checkpoint_commit": "first", "timestamp_epoch": 3},
            {"schema_version": 1, "event_type": "phase_started", "working_dir": str(second), "timestamp_epoch": 1},
            {"schema_version": 99, "event_type": "checkpoint", "working_dir": str(second), "timestamp_epoch": 0},
            {"schema_version": 1, "event_type": "checkpoint", "working_dir": str(self.root / "other"), "timestamp_epoch": 2},
        ]
        compact = json.dumps(events[0], separators=(",", ":"))
        _ = (runs / "a.jsonl").write_text(compact + "\n" + json.dumps(events[1]) + "\n")
        _ = (runs / "b.jsonl").write_text("\n".join(json.dumps(event) for event in events[2:]) +
                                            '\n{"event_type":"progress_reported",broken JSON}\n')
        decode = cast(Callable[[str], dict[str, object] | None], getattr(pass_recorder, "json_object"))
        with patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(runs.parent)}), \
             patch.object(pass_recorder, "json_object", wraps=decode) as parsed:
            found = progress_history.events_for_worktrees((first, second), frozenset({"checkpoint", "phase_started"}))
        self.assertEqual([event["timestamp_epoch"] for event in found], [1, 3])
        self.assertEqual([event["working_dir"] for event in found], [str(second), str(first)])
        self.assertEqual(parsed.call_count, 4)

    def test_fixed_run_owner_survives_clear_and_uses_the_current_staff_folder_and_git_branch(self) -> None:
        isolate_fixture_git(self, self.root)
        owner = fixture_member("showrunner", name="progress")
        first, second = self.root / "first", self.root / "second"
        first.mkdir()
        second.mkdir()
        _ = subprocess.run(["git", "init", "-b", "current-branch", str(second)],
                           capture_output=True, check=True)
        row = fixture_member("unit", name="progress", parent=owner.id,
                             worktree=staff.PresentWorktree(remote.local_machine(), first))
        run = self.root / "run"
        state: dict[str, object] = {"owner_staff_id": row.id,
                                   "main_agent": {"session_id": row.current_session},
                                   "working_dir": str(first), "branch": "old-branch"}
        write = cast(Callable[[Path, dict[str, object]], None], getattr(pass_recorder, "write_state"))
        read = cast(Callable[[Path], dict[str, object]], getattr(pass_recorder, "read_state"))
        _ = self.enterContext(patch.object(unit_runs, "RUN_ROOT", self.root))
        _ = staff.set_run(row.id, staff.OpenRun(run))
        write(run, state)
        _ = staff.clear_run(row.id, run)
        with patch.object(unit_runs, "run_is_open", side_effect=AssertionError("state writes must not read run openness")):
            write(run, {**state, "production": "progress", "unit": "progress"})
        path = run / unit_runs.STATE_FILE
        stored = cast(dict[str, object], json.loads(path.read_text()))
        for key in ("production", "unit", "branch"):
            self.assertNotIn(key, stored)
        before = path.read_bytes(), path.stat().st_mtime_ns
        replacement = fixture_runtime_id("replacement-run-director")
        _ = staff.update_current_session(row.id, staff.StaffId(replacement))
        _ = staff.set_worktree(row.id, staff.PresentWorktree(remote.local_machine(), second), expected=row.worktree)
        current = read(run)
        self.assertEqual(current["owner_staff_id"], row.id)
        from scripts.usage import collect
        for member, backend in ((row, staff.ClaudeBackend()), (owner, staff.CodexBackend(self.root / "director-codex"))):
            with self.subTest(kind=member.kind, family=backend.family):
                current_member = staff.local_snapshot().by_id(member.id)
                assert current_member is not None
                fixture_session(current_member.current_session, backend)
                resolved = pass_recorder.staff_directory({"owner_staff_id": member.id}, staff.snapshot())
                agent = cast(dict[str, object], resolved["main_agent"])
                self.assertEqual(agent["family"], backend.family)
                evidence: dict[collect.Agent, tuple[Assignment, ...]] = {}
                collect.director_evidence([json.dumps({**resolved, "timestamp": "2026-11-11T10:00:00Z"}).encode()],
                                          "fixture", evidence)
                self.assertEqual(len(evidence), 1)
        from scripts.whoami import agent_accounts
        from scripts.whoami.account_test_support import write_codex_auth

        default = Path.home() / ".codex"
        default.mkdir(parents=True, exist_ok=True)
        notes = self.root / "account-notes"
        notes.mkdir()
        _ = (notes / "codex2.md").write_text("---\nlogin: director@example.invalid\n---\n")
        write_codex_auth(default, "director@example.invalid")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"AGENT_NOTES_DIR": str(notes)})))
        self.assertEqual(agent_accounts.codex_account(default),
                         agent_accounts.KnownCodexAccount(default, "director@example.invalid", "codex2"))
        for folder in ("sessions", "archived_sessions"):
            with self.subTest(numbered_account=folder):
                numbered = fixture_member("unit", name="numbered-" + folder, parent=owner.id)
                self.assertIsInstance(numbered.home, staff.HomeUnknown)
                transcript = Path.home() / ".codex2" / folder / f"{numbered.current_session}.jsonl"
                transcript.parent.mkdir(parents=True, exist_ok=True)
                transcript.touch()
                self.assertFalse((transcript.parent.parent / "auth.json").exists())
                self.assertNotIn(transcript.parent.parent, agent_accounts.codex_homes(default))
                with patch.dict(os.environ, {"CODEX_HOME": ""}):
                    resolved = pass_recorder.staff_directory({"owner_staff_id": numbered.id}, staff.snapshot())
                agent = cast(dict[str, object], resolved["main_agent"])
                self.assertEqual(agent["family"], "codex")
                evidence = {}
                collect.director_evidence([json.dumps({**resolved, "timestamp": "2026-11-11T10:00:00Z"}).encode()],
                                          "fixture", evidence)
                self.assertEqual(len(evidence), 1)
        self.assertEqual((current["working_dir"], current["branch"]), (str(second), "current-branch"))
        _ = subprocess.run(["git", "-C", str(second), "symbolic-ref", "HEAD", "refs/heads/next-branch"],
                           capture_output=True, check=True)
        self.assertEqual(read(run)["branch"], "next-branch")
        self.assertEqual(unit_runs.director(run), replacement)
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        current["status"] = "custom-outcome"
        current["finished_at"] = 100
        write(run, current)
        _ = staff.clear_run(row.id, run)
        _ = staff.set_worktree(row.id, staff.PresentWorktree(remote.local_machine(), first),
                               expected=staff.PresentWorktree(remote.local_machine(), second))
        finished = read(run)
        self.assertEqual(finished["working_dir"], str(first))
        history = self.root / "history.jsonl"
        _ = history.write_text(json.dumps({"working_dir": str(second), "branch": "current-branch"}) + "\n")
        finished["history_file"] = str(history)
        write(run, finished)
        preserved = [(file.read_bytes(), file.stat().st_mtime_ns) for file in (path, history)]
        self.assertEqual(progress_history.move_run(history, second, first, "another-branch"), [])
        self.assertEqual([(file.read_bytes(), file.stat().st_mtime_ns) for file in (path, history)], preserved)

    def test_plan_history_finds_folderless_runs_after_the_staff_folder_changes(self) -> None:
        owner = fixture_member("showrunner", name="progress")
        row = fixture_member("unit", name="progress", parent=owner.id,
                             worktree=staff.PresentWorktree(remote.local_machine(), self.root / "first"))
        runs = self.root / "history/runs"
        runs.mkdir(parents=True)
        history = runs / "run.jsonl"
        events = [
            {"owner_staff_id": row.id, "event_type": "run_started", "main_agent": {"session_id": row.current_session},
             "plan_doc": "plan.md", "run_started_at": 100},
            {"event_type": "phase_started", "phase_id": "1", "phase_instance_id": "phase-1",
             "timestamp_epoch": 110},
            {"event_type": "phase_finished", "phase_id": "1", "phase_instance_id": "phase-1",
             "timestamp_epoch": 140, "phase_elapsed_seconds": 30, "status": "completed"},
        ]
        _ = history.write_text("".join(json.dumps(event) + "\n" for event in events))
        before = history.read_bytes()
        destination = self.root / "second"
        destination.mkdir()
        plan = destination / "plan.md"
        _ = plan.write_text("# Plan\n\n### Phase 1 — History · status: done\n")
        _ = staff.set_worktree(row.id, staff.PresentWorktree(remote.local_machine(), destination), expected=row.worktree)
        with patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(runs.parent)}):
            self.assertEqual(plan_history.plan_runs(plan), [history])
            record = phase_table.build_plan(plan)
        phase = record.phases[0]
        self.assertIsInstance(phase, phase_table.DonePhase)
        assert isinstance(phase, phase_table.DonePhase)
        self.assertIsInstance(phase.times, phase_table.CompletedPhaseTiming)
        assert isinstance(phase.times, phase_table.CompletedPhaseTiming)
        self.assertEqual(phase.times.seconds, 30)
        self.assertEqual(history.read_bytes(), before)

        resolve_timing = cast(Callable[[Path, str, str, float], progress_history.ProjectTiming],
                              getattr(progress_history, "_resolve_project_timing"))
        for recorded_folder, expected_start in ((None, 80.0), ("", 80.0),
                                               (str(destination), 80.0), (str(self.root / "first"), 100_000.0)):
            with self.subTest(recorded_folder=recorded_folder):
                started: dict[str, object] = {**events[0], "branch": "recorded-branch", "project_started_at": 80}
                if recorded_folder is not None:
                    started["working_dir"] = recorded_folder
                _ = history.write_text(json.dumps(started) + "\n")
                recorded_bytes = history.read_bytes()
                with patch.dict(os.environ, {"UNIT_HISTORY_DIR": str(runs.parent)}):
                    timing = resolve_timing(destination, "recorded-branch", "", 100_000)
                self.assertEqual(timing["started_at"], expected_start)
                self.assertEqual(timing["source"], "history_recorded" if expected_start == 80 else "run_started")
                self.assertEqual(history.read_bytes(), recorded_bytes)

    def test_state_and_events_follow_staff_without_rewriting_the_run(self) -> None:
        owner = fixture_member("showrunner", name="progress")
        first = self.root / "first"
        row = fixture_member("unit", name="progress", parent=owner.id,
                             worktree=staff.PresentWorktree(remote.local_machine(), first))
        worker = fixture_worker("impl", row.id)
        run = self.root / "run"
        run.mkdir()
        history = self.root / "history.jsonl"
        state: dict[str, object] = {"owner_staff_id": row.id,
            "main_agent": {"session_id": row.current_session},
            "working_dir": str(first), "worktree": first.name,
            "plan_doc": str(first / "plan.md"), "history_file": str(history),
            "pass": {"impl": {"worker_id": worker.id, "called_agent": {
                "family": "codex", "session_id": worker.current_session, "model": "turn-model"}}},
        }
        write = cast(Callable[[Path, dict[str, object]], None], getattr(pass_recorder, "write_state"))
        read = cast(Callable[[Path], dict[str, object]], getattr(pass_recorder, "read_state"))
        append = cast(Callable[[dict[str, object], dict[str, object]], None],
                      getattr(pass_recorder, "append_event"))
        write(run, state)
        append(state, {**state, "event_type": "run_started"})
        path = run / "progress_history_state.json"
        stored = cast(dict[str, object], json.loads(path.read_text()))
        self.assertNotIn("working_dir", stored)
        self.assertNotIn("worktree", stored)
        self.assertEqual(stored["plan_doc"], "plan.md")
        passed = cast(dict[str, dict[str, object]], stored["pass"])["impl"]
        self.assertEqual(passed["called_agent"], {"model": "turn-model"})
        recorded = cast(dict[str, object], json.loads(history.read_text()))
        self.assertEqual(recorded["working_dir"], str(first))
        self.assertEqual(recorded["plan_doc"], "plan.md")
        before = [(item.read_bytes(), item.stat().st_mtime_ns) for item in (path, history)]
        destination = self.root / "second"
        _ = staff.set_worktree(row.id, staff.PresentWorktree(remote.local_machine(), destination), expected=row.worktree)
        loaded = read(run)
        self.assertEqual(loaded["working_dir"], str(destination))
        self.assertEqual(loaded["worktree"], destination.name)
        event = pass_recorder.staff_directory(dict(recorded), staff.snapshot())
        self.assertEqual(event["working_dir"], str(first))
        self.assertEqual([(item.read_bytes(), item.stat().st_mtime_ns) for item in (path, history)], before)


if __name__ == "__main__":
    _ = unittest.main()

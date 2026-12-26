"""Test Claude launcher arguments, staff identity, and pass records."""

from __future__ import annotations

from scripts.agents import remote

from scripts.lib import test_hang_guard
from scripts.lib.fork_test_support import ForkChildren
from scripts.lib.git_test_support import commit_repository, fixture_git_environment
from scripts.production import staff, unit_config
from scripts.production.staff_test_support import isolated_staff_file

from scripts.lib.test_models_registry import registry_text, write_registry

from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from importlib import import_module
import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from textwrap import indent
from types import ModuleType
from typing import ClassVar, TextIO, TypedDict, cast, override
from unittest.mock import patch

from scripts.direct import work_record
from scripts.direct.recorder_fixture import LauncherFixture, configure_launcher_fixture, launcher_environment, prepare_launcher_runtime
from scripts.direct.test_phase_reservation import isolate_fixture_git, make_fixture_worktree, model_worktree_environment
from scripts.production.cli_fixture import invoke_cli, process_boundary_for_case

from scripts.lint.memory_test_support import config_environment, write_config_fixture


DIRECT_DIR = Path(__file__).parent
AGENTS_DIR = DIRECT_DIR.parent / "agents"


@dataclass(frozen=True)
class FirstDispatchArtifact:
    """A completed first dispatch publishes this file."""

    relative: Path
    content: bytes
    mode: int

def snapshot_files(root: Path) -> dict[Path, bytes]:
    """Read regular files before a dispatch."""
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*")
            if path.is_file() and not path.is_symlink()}

def changed_files(root: Path, before: dict[Path, bytes]) -> tuple[FirstDispatchArtifact, ...]:
    """Keep files that the dispatch changed."""
    return tuple(FirstDispatchArtifact(relative, content, (root / relative).stat().st_mode)
                 for relative, content in snapshot_files(root).items()
                 if before.get(relative) != content)


CLAUDE_REGISTRY = registry_text({'roles': {'worker': 'claude:opus:high', 'worker.review': None}, 'claude.agents': {'opus': 'low,medium,high,xhigh,max'}})

@contextmanager
def direct_launcher_helpers() -> Generator[None]:
    """Run synchronous helper entry points with the launcher's warm imports."""
    real_run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

    def fixture_command(command: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
        if len(command) < 2 or Path(command[1]).name not in {
                "progress_history.py", "pass_record.py", "phase_reservation.py", "worker_state.py", "build_folders.py"}:
            return real_run(command, **options)
        script = command[1]
        module = ModuleType("launcher_helper")
        module.__file__ = script

        def helper_main() -> int:
            _ = runpy.run_path(script, run_name="__main__")
            return 0

        environment = cast(Mapping[str, str], options.get("env", os.environ))
        directory = Path(cast(str | Path, options.get("cwd") or Path.cwd()))
        captured = bool(options.get("capture_output"))
        output = options.get("stdout")
        errors = options.get("stderr")
        merged_pipe = output == subprocess.PIPE and errors == subprocess.STDOUT
        result = invoke_cli(module, helper_main, list(command[2:]), environment, directory,
                            combined_output=merged_pipe)
        if not captured and output not in (subprocess.PIPE, subprocess.DEVNULL):
            _ = cast(TextIO, output if output is not None else sys.stdout).write(result.stdout)
        if not captured and not merged_pipe and errors not in (subprocess.PIPE, subprocess.DEVNULL):
            destination = output if errors == subprocess.STDOUT else errors
            fallback = sys.stdout if errors == subprocess.STDOUT else sys.stderr
            if destination != subprocess.DEVNULL:
                _ = cast(TextIO, destination if destination is not None else fallback).write(result.stderr)
        if merged_pipe:
            result = subprocess.CompletedProcess(list(command), result.returncode, result.stdout, None)
        if options.get("check"):
            result.check_returncode()
        return result

    with patch.object(subprocess, "run", fixture_command):
        yield



STUB_CLAUDE = """#!/usr/bin/env python3
import json
import os
import pathlib
import sys

root = pathlib.Path(os.environ['STUB_CLAUDE_ROOT'])
if sys.argv[1] == '--bg':
    settings = json.loads(sys.argv[sys.argv.index('--settings') + 1])['env']
    session = pathlib.Path(settings['UNIT_RUN_DIR'])
    with (session / 'dispatch_events.txt').open('a') as events:
        events.write('open\\n')
    baseline = session / 'phases/3/phase_baseline'
    if baseline.exists():
        (session / 'baseline-at-worker-open').write_bytes(baseline.read_bytes())
    if os.environ.get('TEST_WORKER_STARTED'):
        pathlib.Path(os.environ['TEST_WORKER_STARTED']).touch()
    (root / 'launch_args.json').write_text(json.dumps(sys.argv[1:]))
    (root / 'launch_cwd.txt').write_text(str(pathlib.Path.cwd()))
    (root / 'launch_environment.json').write_text(json.dumps({
        key: os.environ.get(key, '')
        for key in ('CLAUDE_CONFIG_DIR', 'CLAUDE_CODE_REMOTE_MEMORY_DIR')
    }))
    (root / 'worker_state').write_text('busy')
    own_summary = root / 'own_summary.bin'
    if own_summary.exists():
        pathlib.Path(os.environ['STUB_SUMMARY']).write_bytes(own_summary.read_bytes())
    name = sys.argv[sys.argv.index('--name') + 1]
    import uuid
    session_id = 'abc12345-' + str(uuid.uuid5(uuid.NAMESPACE_URL, name))[9:]
    projects = pathlib.Path(os.environ.get('CLAUDE_CONFIG_DIR') or str(root / '.claude')) / 'projects/fixture'
    projects.mkdir(parents=True, exist_ok=True)
    (projects / f'{session_id}.jsonl').write_text(json.dumps({'type': 'assistant', 'message': {'stop_reason': 'end_turn'}}) + '\\n')
    registry = pathlib.Path(os.environ.get('NOTIFIER_SESSIONS_DIR', str(root / 'sessions')))
    registry.mkdir(parents=True, exist_ok=True)
    (registry / f"{os.environ['FIXTURE_BACKEND_PID']}.json").write_text(json.dumps({
        'id': 'abc12345', 'sessionId': session_id,
        'name': name, 'pid': int(os.environ['FIXTURE_BACKEND_PID']),
        'procStart': os.environ['FIXTURE_BACKEND_START'], 'updatedAt': 1, 'messagingSocketPath': ''}))
    print(f'backgrounded · abc12345 · {name}')
elif sys.argv[1:3] == ['agents', '--json']:
    unreadable = root / 'unreadable_listing_once'
    if unreadable.exists():
        unreadable.unlink()
        print('not JSON')
        sys.exit(0)
    status = (root / 'worker_state').read_text().strip()
    if status == 'busy':
        (root / 'worker_state').write_text('idle')
    launch_args = root / 'launch_args.json'
    name = 'fixture-impl'
    if launch_args.exists():
        arguments = json.loads(launch_args.read_text())
        name = arguments[arguments.index('--name') + 1]
    session_id = json.loads(next((root / 'sessions').glob('*.json')).read_text())['sessionId']
    print(json.dumps([{'id': 'abc12345', 'sessionId': session_id, 'name': name, 'status': status}]
                     if status != 'gone' else []))
elif sys.argv[1] == 'logs':
    pane = root / 'pane.bin'
    sys.stdout.buffer.write(pane.read_bytes() if pane.exists() else b'stub Claude log\\n')
else:
    sys.exit(2)
"""

STUB_SEND = """#!/usr/bin/env python3
import json
import os
import pathlib
import sys

root = pathlib.Path(os.environ['STUB_CLAUDE_ROOT'])
(root / 'delivered_to.txt').write_text(sys.argv[sys.argv.index('--to') + 1])
transcript = pathlib.Path(os.environ['STUB_TRANSCRIPT'])
from scripts.production import staff, session_staff
rows = staff.local_snapshot()
worker = rows.by_current_session(transcript.name.removesuffix('.jsonl'))
if worker is not None:
    (root / 'follow_cwd.txt').write_text(str(session_staff.worker_directory(rows, worker.id)))
(root / 'delivered_message.txt').write_text(pathlib.Path(sys.argv[sys.argv.index('--file') + 1]).read_text())
behavior = os.environ.get('STUB_SEND_BEHAVIOR', 'complete')
if behavior == 'queued':
    print('QUEUED')
    sys.exit(0)
with transcript.open('a') as output:
    output.write(json.dumps({'type': 'assistant', 'message': {'stop_reason': 'end_turn'}}) + '\\n')
pathlib.Path(os.environ['STUB_SUMMARY']).write_text('Claude follow-up summary\\n')
if behavior == 'gone':
    (root / 'worker_state').write_text('gone\\n')
if behavior == 'unreadable_once':
    (root / 'unreadable_listing_once').write_text('yes\\n')
print('SENT: fixture')
"""


class OpenPass(TypedDict):
    worker_id: str
    kind: str
    status: str


# "pass" is a keyword, so the recorder's state key needs the functional form.
ProgressState = TypedDict("ProgressState", {"pass": dict[str, OpenPass]})


@dataclass(frozen=True)
class LauncherSetupFile:
    relative: Path
    content: bytes
    mode: int


@dataclass(frozen=True)
class CompletedLauncherSetup:
    root: Path
    files: tuple[LauncherSetupFile, ...]
    result: subprocess.CompletedProcess[str]
    parent: str


class AssignClaudeLauncherFixture(LauncherFixture):
    """Every worker carries a kind, and the board line says which."""

    assign_script: Path = Path()
    model_environment: dict[str, str] = {}
    direct_cli_calls: ClassVar[bool] = False
    completed_setups: ClassVar[dict[str, CompletedLauncherSetup]] = {}

    @classmethod
    @override
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.completed_setups = {}
        cls.addClassCleanup(cls.completed_setups.clear)

    def first_worker_launch(self, *, repair: bool = False) -> tuple[Path, subprocess.CompletedProcess[str]]:
        """Copy the real first launch state before a later launch."""
        key = "repair" if repair else "first"
        session = self.root / "first-launch"
        if key not in self.completed_setups:
            before = snapshot_files(self.root)
            if repair:
                session, result = self.first_worker_launch()
                self.open_repair_round(session)
            else:
                session = self.start_phase("first-launch")
                result = self.worker_launch(session)
            files = tuple(LauncherSetupFile(artifact.relative, artifact.content, artifact.mode)
                          for artifact in changed_files(self.root, before))
            self.completed_setups[key] = CompletedLauncherSetup(self.root, files, result, self.staff_parent)
        else:
            completed = self.completed_setups[key]
            for artifact in completed.files:
                path = self.root / artifact.relative
                path.parent.mkdir(parents=True, exist_ok=True)
                _ = path.write_bytes(artifact.content.replace(os.fsencode(completed.root), os.fsencode(self.root)))
                path.chmod(artifact.mode)
            self.__dict__["staff_parent"] = completed.parent
        return session, self.completed_setups[key].result

    @override
    def setUp(self) -> None:
        super().setUp()
        self.prompt_file: Path = self.root / "implementation_prompt.md"
        self.assign_script = self.root / "scripts" / "direct" / "assign.sh"
        _ = self.staff_parent

    @cached_property
    def staff_parent(self) -> str:
        from scripts.production.staff_test_support import isolated_staff_file, unit_membership

        root = self.root.resolve()
        isolate_fixture_git(self, root)
        self.model_environment = model_worktree_environment(root, root)
        main = root / "rust" / "project"
        main.parent.mkdir()
        _ = self.working_dir.rename(main)
        with patch.dict(os.environ, self.model_environment), isolated_staff_file(root / "staff.json", {}):
            self.working_dir: Path = make_fixture_worktree(main, "fixture", "project")
            # Git ignores .unit.toml, so the unit configuration goes in the linked checkout the unit uses.
            with patch.dict(os.environ, config_environment(self.root)):
                _ = unit_config.write(self.working_dir, unit_config.UnitConfig(
                    unit_config.PlanFile(Path("plan.md")), unit_config.NoAppPort(), ()))
            parent = unit_membership("fixture", "fixture")
            parent = staff.set_worktree(parent.id, staff.PresentWorktree(remote.local_machine(), self.working_dir), expected=parent.worktree)
        return parent.id

    @override
    def prepare_fixture(self) -> None:
        environment = {**fixture_git_environment(self.root), "HOME": str(self.root), "TMPDIR": str(self.root)}
        with patch.dict(os.environ, environment, clear=True):
            self.prepare_project(
                "feature/workers", "implementation_prompt.md", "Write the retry path.\n",
                (
                    "# whole: 1..", "unit_progress_interval_seconds=180",
                    "# whole: 1..", "claude_worker_register_wait_secs=30",
                    "# range: 0..", "claude_worker_poll_secs=15",
                    "# whole: 1..", "unit_compact_above_tokens=100000",
                    "# whole: 1..", "max_fix_attempts=3", "# whole: 1..", "max_reopens=3",
                    "# whole: 2..", "stalled_rounds=3",
                    "# whole: 1..", "runaway_rounds=10", "# range: 5e-324..", "repair_rounds_per_finding=2",
                    "# whole: 1..", "min_repair_budget=2", "# whole: 1..", "max_consecutive_same_kind_passes=6",
                    "# whole: 0..", "max_review_cancellations=1", "# whole: 1..", "routing_from_round=4",
                    "# whole: 1..", "review_after_failed_fixes=2", "",
                ), CLAUDE_REGISTRY,
            )
            _ = write_config_fixture(self.config_file, self.config_file.read_text(encoding="utf-8"))
            # The worktree model and a phase launch need HEAD; the base commit is empty.
            _ = commit_repository(self.working_dir, "base", allow_empty=True)
        (self.root / "codex").symlink_to(sys.executable)
        _ = (self.root / "paths").write_text("src/\n")
        notes = self.root / "notes"
        notes.mkdir()
        _ = (notes / "claude2.md").write_text("---\nlogin: worker@example.invalid\n---\n")
        _ = (self.root / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "worker@example.invalid"},
        }))
        self.assign_script = self.build_script_tree()

    @override
    def start_phase(self, name: str) -> Path:
        session = super().start_phase(name)
        state_file = session / "progress_history_state.json"
        state = cast(dict[str, object], json.loads(state_file.read_text()))
        state["owner_staff_id"] = self.staff_parent
        _ = state_file.write_text(json.dumps(state))
        _ = cast(object, self.enterContext(isolated_staff_file(self.root / "staff.json", {})))
        return session

    def build_script_tree(self) -> Path:
        """Copy the real wrapper beside a stub agent, so nothing calls a model."""
        direct_dir, agents, lib = prepare_launcher_runtime(self.root)
        _ = (self.root / "scripts/__init__.py").write_text(
            "from pkgutil import extend_path\n__path__ = extend_path(__path__, __name__)\n")
        # Keep each copied module in the fixture checkout.
        for relative in ("agents/staff_record.py", "astra/astra_work.py",
                     "lib/nix_env.py", "lib/scratch.py",
                     "message/relay_identity.py", "message/repeat_guard.py",
                     "production/showrunners.py", "production/staff.py", "whoami/account.py"):
            destination = self.root / "scripts" / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            _ = shutil.copy2(DIRECT_DIR.parent / relative, destination)
        for name in ("conf.py", "conf_reads.py", "conf.sh", "conf_record.sh"):
            _ = shutil.copy2(DIRECT_DIR.parent / "lib" / name, lib / name)
        _ = shutil.copy2(DIRECT_DIR.parent / "lib/nix_env.py", lib / "nix_env.py")
        configure_launcher_fixture(direct_dir / "assign.sh")
        # Retained child tests call the child API through a private test entry.
        child_entry = direct_dir / "assign.py"
        child_bootstrap = "\n".join((
            "import os, sys",
            "from pathlib import Path",
            "import scripts.direct",
            f"scripts.direct.__path__ = [{str(DIRECT_DIR)!r}, *scripts.direct.__path__]",
            "from scripts.direct import assign, assign_claude",
        )) + "\n"
        child_source = "\n".join((
            "assign.SCRIPTS = assign_claude.SCRIPTS = Path(__file__).resolve().parent",
            "assign.PYTHON = assign_claude.PYTHON = str(assign.SCRIPTS.parent / 'lib/py')",
            "assign.PASS_RECORD = str(assign.SCRIPTS / 'pass_record.py')",
            "args = assign.parse_arguments()",
            "env = dict(os.environ)",
            "cwd, prompt = Path(args.cwd).resolve(), Path(args.prompt).resolve()",
            "run, phase = assign.prepare_run(args, cwd, prompt, env)",
            "role = 'impl' if args.role == 'implement' else args.role",
            "model = assign.resolve_model(args, role, env)",
            "check = assign.call([assign.PYTHON, assign.PASS_RECORD, 'check-launch', '--session-dir', str(run), '--pass-kind', role, '--phase-id', phase, '--prompt-file', str(prompt), '--fix-cause', args.fix_cause], env, check=False)",
            "if check.returncode: raise SystemExit(3 if check.returncode == 3 else 2)",
            "slot = args.to or args.new_worker or role",
            "worker = assign_claude.ClaudeFollowUp(args.to) if args.to else assign_claude.NewClaudeWorker()",
            "code = assign_claude.run(assign_claude.ClaudeLaunch(run, phase, cwd, prompt, role, slot, args.fix_cause, args.pass_number, model[1], model[2], worker, ('bash', str(assign.SCRIPTS / 'assign.sh'), *sys.argv[1:]), env))",
            "raise SystemExit(code)",
        )) + "\n"
        if self.direct_cli_calls:
            child_source = ("from scripts.direct.assign_claude_test_support import direct_launcher_helpers\n"
                            + "with direct_launcher_helpers():\n" + indent(child_source, "    "))
        _ = child_entry.write_text(child_bootstrap + child_source)
        _ = shutil.copy2(AGENTS_DIR / "claude_account.sh", agents / "claude_account.sh")
        claude = self.root / "claude-bin"
        _ = claude.write_text(STUB_CLAUDE, encoding="utf-8")
        claude.chmod(0o755)
        sender = self.root / "send"
        _ = sender.write_text(STUB_SEND, encoding="utf-8")
        sender.chmod(0o755)
        opening_sender = self.root / "opening-send.py"
        _ = opening_sender.write_text("import json, os, pathlib, sys\n"
            + "root = pathlib.Path(os.environ['STUB_CLAUDE_ROOT'])\n"
            + "rows = json.loads(pathlib.Path(os.environ['STAFF_FILE']).read_text())['rows']\n"
            + "(root / 'staff-at-work.json').write_text(json.dumps(rows))\n"
            + "(root / 'opening-message.txt').write_text(pathlib.Path(sys.argv[sys.argv.index('--file') + 1]).read_text())\n"
            + "print('SENT: fixture')\n")
        return direct_dir / "assign.sh"

    @override
    def environment(self) -> dict[str, str]:
        parent = self.staff_parent
        environment = {**launcher_environment(self.root), **self.model_environment}
        environment["CLAUDE_BIN"] = str(self.root / "claude-bin")
        environment["STUB_CLAUDE_ROOT"] = str(self.root)
        environment["NOTIFIER_SESSIONS_DIR"] = str(self.root / "sessions")
        environment["STAFF_FILE"] = str(self.root / "staff.json")
        environment["CODEX_THREAD_ID"] = parent
        _ = environment.pop("STAFF_ID", None)
        from scripts.message import sessions
        environment["FIXTURE_BACKEND_PID"] = str(os.getpid())
        environment["FIXTURE_BACKEND_START"] = sessions.process_start(os.getpid()) or ""
        environment["CLAUDE_WORKER_SEND_SCRIPT"] = str(self.root / "opening-send.py")
        environment["AGENT_NOTES_DIR"] = str(self.root / "notes")
        # The copied shell helper uses the real account policy, while identity
        # and configuration stay in this fixture's home.
        environment["PYTHONPATH"] = str(DIRECT_DIR.resolve().parent / "lib/python_startup")
        for name in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN",
                     "CLAUDE_CODE_REMOTE_MEMORY_DIR", "CODEX_HOME"):
            _ = environment.pop(name, None)
        environment["TEST_WAIT_HELPER"] = str(DIRECT_DIR.resolve() / "wait_for_test_state.py")
        environment["UNIT_RUN_ROOT"] = str(self.root / "runs")
        environment["TEST_HEARTBEAT_READY"] = str(self.root / "heartbeat-ready")
        return environment

    def assign_command(self, session: Path, *options: str, kind: str = "impl",
                          slot: str = "impl") -> list[str]:
        if "--phase" not in options:
            directory = session / "phases"
            directory.mkdir(exist_ok=True)
            phase = directory / "3"
            # The recorder keeps the work record in the phase folder. The link moves it to the run folder.
            record = phase / work_record.FILE
            if not phase.is_symlink() and list(phase.glob("*")) == [record]:
                _ = record.replace(session / work_record.FILE)
                phase.rmdir()
            if not phase.exists():
                phase.symlink_to("..", target_is_directory=True)
        command = ["bash", str(self.assign_script), "--role", "implement" if kind == "impl" else kind,
                   "--session-dir", str(session), "--cwd", str(self.working_dir),
                   "--prompt", str(self.prompt_file), "--paths", str(self.root / "paths")]
        if "--to" not in options:
            command += ["--new-worker", slot]
        command += list(options)
        return [str(self.root / "codex"), "-c",
                "import subprocess, sys; raise SystemExit(subprocess.call(sys.argv[1:]))", *command]

    def launch_environment(self, session: Path, slot: str = "impl") -> dict[str, str]:
        environment = self.environment()
        environment["STUB_SUMMARY"] = str(session / f"impl_summary_{slot}.txt")
        return environment

    def launch(self, session_dir: Path, kind: str, slot: str) -> subprocess.CompletedProcess[str]:
        return self.worker_launch(session_dir, kind=kind, slot=slot)

    def checked_launch(
        self, session: Path, *options: str, kind: str = "impl",
    ) -> subprocess.CompletedProcess[str]:
        environment = self.launch_environment(session)
        _ = environment.pop("TEST_LEGACY_LAUNCH", None)
        environment["TEST_WORKER_STARTED"] = str(session / "worker-started")
        environment["STUB_SUMMARY"] = str(session / "phases" / "3" / "impl_summary_impl.txt")
        return self.run_assignment(self.assign_command(session, *options, kind=kind), environment)

    def run_assignment(self, command: list[str], environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
        """Run the same private child entry in both execution modes."""
        if not self.direct_cli_calls or process_boundary_for_case(self):
            return subprocess.run(command, check=False, capture_output=True, text=True,
                                  env=environment, timeout=test_hang_guard.TEST_HANG_GUARD_SECS)
        direct_package = import_module("scripts.direct")
        from scripts.direct import assign, assign_claude

        direct = self.assign_script.parent
        entry = self.assign_script.with_suffix(".py")
        arguments = command[command.index(str(self.assign_script)) + 1:]
        module = ModuleType("claude_assignment")
        module.__file__ = str(entry)

        def child_main() -> int:
            _ = runpy.run_path(str(entry), run_name="__main__")
            return 0

        def run_warm() -> int:
            with (patch.object(direct_package, "__path__", list(cast(Sequence[str], getattr(direct_package, "__path__")))),
                  patch.object(assign, "SCRIPTS", direct),
                  patch.object(assign, "PYTHON", str(direct.parent / "lib/py")),
                  patch.object(assign_claude, "SCRIPTS", direct),
                  patch.object(assign_claude, "PYTHON", str(direct.parent / "lib/py")),
                  direct_launcher_helpers()):
                result = invoke_cli(module, child_main, arguments, environment, self.working_dir)
            _ = sys.stdout.write(result.stdout)
            _ = sys.stderr.write(result.stderr)
            return result.returncode

        with ForkChildren() as children:
            result = children.start(run_warm).result()
        return subprocess.CompletedProcess(command, result.returncode, result.stdout, result.stderr)

    def launch_records(self, session: Path, kind: str) -> list[dict[str, object]]:
        path = self.history_dir / "runs" / f"{session.name}.jsonl"
        return [cast(dict[str, object], json.loads(line)) for line in path.read_text().splitlines()
                if cast(dict[str, object], json.loads(line)).get("event_type") == kind]

    def claim_fixture(self, session: Path, status: str) -> tuple[dict[str, str], Path]:
        """Phase 3 awaits its first touch over `reviewed.txt`; a stub cargo-berth answers `status`."""
        phase_dir = session / "phases" / "3"
        phase_dir.mkdir(parents=True, exist_ok=True)
        _ = (phase_dir / "delegated_phase_reservation_state.json").write_text(
            json.dumps({"kind": "enrolled_awaiting_first_touch", "phase": "3"}), encoding="utf-8")
        _ = (phase_dir / "files").write_text("reviewed.txt\nsrc/\n", encoding="utf-8")
        binaries = session / "claim-bin"
        binaries.mkdir()
        calls = session / "berth-calls.txt"
        answer = json.dumps({"status": status, "message": "held by another run" if status != "clear" else "",
                             "payload": {"data": {"acquisition": {
                                 "reservation_id": "r1", "coordination_run_id": "c1", "phase_start_head": "h1"}}}})
        berth = binaries / "cargo-berth"
        _ = berth.write_text(f"""#!/usr/bin/env bash
printf '%s %s\\n' "$CARGO_BERTH_SESSION_ID" "$*" >> {calls}
printf 'claim\\n' >> {session / "dispatch_events.txt"}
printf '%s\\n' '{answer}'
""", encoding="utf-8")
        berth.chmod(0o755)
        environment = self.environment()
        environment["PATH"] = str(binaries) + os.pathsep + environment["PATH"]
        environment["CLAUDE_CODE_SESSION_ID"] = "sid-director"
        return environment, calls

    def worker_launch(
        self, session_dir: Path, *, to: str = "", slot: str = "impl",
        kind: str = "impl", behavior: str = "complete", resolves_round: bool = False,
        fix_cause: str = "",
    ) -> subprocess.CompletedProcess[str]:
        options: list[str] = []
        if to:
            options.extend(("--to", to))
        if fix_cause:
            options.extend(("--fix-cause", fix_cause))
        environment = self.launch_environment(session_dir, to or slot)
        if to:
            records = [cast(dict[str, object], json.loads(path.read_text()))
                       for path in (self.root / "sessions").glob("*.json")]
            session_id = next((str(row["sessionId"]) for row in records if row["name"] == to), "")
            if session_id:
                transcript = next((path for home in (".claude2", ".claude")
                                   for path in (self.root / home / "projects").rglob(f"{session_id}.jsonl")), None)
                assert transcript is not None, f"Missing fixture transcript for {session_id}"
                environment.update({"STUB_TRANSCRIPT": str(transcript),
                                    "CLAUDE_PROJECTS_DIR": str(transcript.parent.parent),
                                    "CLAUDE_WORKER_SEND_SCRIPT": str(self.root / "send"),
                                    "STUB_SEND_BEHAVIOR": behavior})
        if resolves_round:
            environment["UNIT_RESOLVES_ROUND"] = "1"
        return self.run_assignment(self.assign_command(session_dir, *options, kind=kind, slot=slot), environment)

    def open_repair_round(self, session_dir: Path) -> None:
        findings = self.root / "scripts" / "direct" / "findings.py"
        for arguments in (
            ("open", "--severity", "blocker", "--title", "Repair retry",
             "--caught-by", "worker"),
            ("dispatch", "--covers", "F001", "--accepted-checks", "Retry preserves queued data"),
        ):
            result = subprocess.run(
                ["python3", str(findings), arguments[0], "--session-dir", str(session_dir),
                 *arguments[1:]],
                check=False, capture_output=True, text=True, env=self.environment(),
                timeout=test_hang_guard.TEST_HANG_GUARD_SECS,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def repair_outcome(self, session_dir: Path) -> str:
        state = cast("dict[str, object]", json.loads(
            (session_dir / "findings_state.json").read_text(encoding="utf-8")
        ))
        rounds = cast("list[dict[str, object]]", state["rounds"])
        return cast("str", rounds[-1]["outcome"])

    def observe_status_at_records(self, *, slot: str, fail_landed: bool = False) -> None:
        """Record the status each copied helper sees before it updates its ledger."""
        direct_dir = self.root / "scripts" / "direct"
        for name, commands in (
            ("pass_record.py", ("finish-pass",)),
            ("findings.py", ("landed", "abandon")),
        ):
            script = direct_dir / name
            probe = f"""import pathlib as _probe_pathlib
import sys as _probe_sys
if len(_probe_sys.argv) > 1 and _probe_sys.argv[1] in {commands!r}:
    _probe_session = _probe_pathlib.Path(
        _probe_sys.argv[_probe_sys.argv.index('--session-dir') + 1]
    )
    _probe_status = (_probe_session / {'impl_status_' + slot!r}).read_text(encoding='utf-8')
    (_probe_session / ('observed_' + _probe_sys.argv[1] + '.txt')).write_text(
        _probe_status, encoding='utf-8'
    )
    if _probe_sys.argv[1] == 'landed' and {fail_landed!r}:
        _probe_sys.exit(17)
"""
            original = script.read_text(encoding="utf-8")
            _ = script.write_text(original.replace(
                "from __future__ import annotations\n",
                "from __future__ import annotations\n" + probe,
                1,
            ), encoding="utf-8")

    def observed_status(self, session_dir: Path, command: str) -> str:
        return (session_dir / f"observed_{command}.txt").read_text(encoding="utf-8")

    def recorded_worker(self, session_dir: Path, slot: str = "impl") -> staff.StaffRow:
        identity = cast(dict[str, object], json.loads((session_dir / f"impl_worker_{slot}.json").read_text()))
        with isolated_staff_file(self.root / "staff.json", {}):
            member = staff.local_snapshot().by_id(staff.native_id(str(identity["staff_id"])))
        assert member is not None
        return member

    def claude_worker(self, session_dir: Path) -> Path:
        sessions = self.root / "sessions"
        sessions.mkdir()
        projects = self.root / ".claude" / "projects" / "fixture"
        projects.mkdir(parents=True)
        session_id = "abc12345-2222-4333-8444-555555555555"
        _ = (sessions / f"{os.getpid()}.json").write_text(json.dumps({
            "id": "abc12345", "sessionId": session_id, "name": "fixture-impl",
            "pid": os.getpid(), "procStart": self.environment()["FIXTURE_BACKEND_START"], "updatedAt": 1,
            "messagingSocketPath": "",
        }), encoding="utf-8")
        transcript = projects / f"{session_id}.jsonl"
        _ = transcript.write_text(
            json.dumps({"type": "assistant", "message": {"stop_reason": "end_turn"}})
            + "\n", encoding="utf-8"
        )
        from scripts.production import staff
        from scripts.production.staff_test_support import fixture_worker, isolated_staff_file
        with isolated_staff_file(self.root / "staff.json", {
            "CLAUDE_CONFIG_DIR": str(projects.parent.parent),
        }):
            worker = fixture_worker("fixture-impl", staff.native_id(self.staff_parent), runtime_id=session_id)
        _ = (session_dir / "impl_worker_impl.json").write_text(json.dumps({
            "staff_id": worker.id, "slot": "impl", "model": "opus",
        }), encoding="utf-8")
        _ = (session_dir / "impl_status_impl").write_text(
            "implemented\n", encoding="utf-8"
        )
        _ = (self.root / "worker_state").write_text("idle\n", encoding="utf-8")
        return transcript

    def claude_launch(
        self, session_dir: Path, registry_row: str, *, kind: str = "impl"
    ) -> subprocess.CompletedProcess[str]:
        registry = self.root / "models.conf"
        _ = write_registry(registry, {"roles": {"worker.implement": "claude:" + registry_row}}, base_text=CLAUDE_REGISTRY)
        environment = self.launch_environment(session_dir)
        return self.run_assignment(self.assign_command(session_dir, kind=kind), environment)

    def open_passes(self, session_dir: Path) -> dict[str, OpenPass]:
        stored = cast(
            "ProgressState",
            json.loads((session_dir / "progress_history_state.json").read_text(encoding="utf-8")),
        )
        return stored["pass"]


class InProcessAssignClaudeLauncherFixture(AssignClaudeLauncherFixture):
    """Run content calls in process after the fixture prepares its child entry."""

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"MODELS_CONFIG_TIER_ONLY": "1"})))
        _ = self.enterContext(patch.object(self, "direct_cli_calls", not process_boundary_for_case(self)))

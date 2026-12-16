"""Start, deliver, and wait for a Claude worker in the assign process."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from io import TextIOWrapper
from pathlib import Path
from typing import cast

from scripts.accounts import accounts, moves
from scripts.agents import member_launch, worker_lifecycle
from scripts.lib import agent_program, conf, models_registry, nix_env, session_folder
from scripts.lib.transcripts import open_transcript
from scripts.message import send_result, session_send, sessions
from scripts.production import staff, worker_admission
from scripts.usage import agents_log


@dataclass(frozen=True)
class ClaudeTurn:
    name: str
    run: Path
    cwd: Path
    prompt: Path
    summary: Path
    log: Path
    model: str
    effort: str
    role: str
    staff_id: str
    workers: bool
    env: Mapping[str, str]


@dataclass(frozen=True)
class PreparedClaudeLaunch:
    """The launch record and the checked shell environment."""
    model: str
    environment: dict[str, str]
    loaded: nix_env.Loaded | nix_env.NoEnvrc
    compact_window: tuple[str, ...]
    role: staff.KnownWorkerRole | staff.WorkerRoleUnknown = field(default_factory=staff.WorkerRoleUnknown)
    test_role: bool = False


class ClaudeLaunchPreparation(Enum):
    AT_START = "prepare the launch at start"


class WorkerFolderPublication(Enum):
    NO_PENDING_FOLDER = "no worker folder needs publication"


class NewWorkerFolderOwner(Enum):
    PENDING_ADMISSION = "staff will publish the new worker after launch"


@dataclass(frozen=True)
class BackgroundClaudeStart:
    short_id: str
    folder: session_folder.PendingWorkerFolder | WorkerFolderPublication


@dataclass(frozen=True)
class TurnsNotCounted:
    """A new worker has no earlier turn to count."""


@dataclass(frozen=True)
class Delivered:
    native_id: str
    turns_before: int | TurnsNotCounted
    launch_environment: Mapping[str, str] = field(default_factory=dict[str, str], repr=False, compare=False)


@dataclass(frozen=True)
class Unchanged:
    """The worker already accepted this assignment."""


@dataclass(frozen=True)
class NotDelivered:
    code: int


class _LaunchFailed(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code: int = code


@contextmanager
def _environment(turn: ClaudeTurn) -> Generator[dict[str, str]]:
    # Staff, accounts, configuration, transcripts, and role history read the process environment.
    saved = dict(os.environ)
    environment = dict(turn.env)
    _ = environment.pop("STAFF_ID", None)
    environment["UNIT_RUN_DIR"] = str(turn.run)
    os.environ.clear()
    os.environ.update(environment)
    try:
        yield environment
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _binary(environment: Mapping[str, str]) -> str:
    try:
        return agent_program.resolve_claude_worker_program(environment)
    except PermissionError as error:
        print(f"claude_worker: {error}", file=sys.stderr)
        raise _LaunchFailed(127) from error
    except FileNotFoundError as error:
        print("claude_worker: no claude binary found.", file=sys.stderr)
        raise _LaunchFailed(127) from error


def _validate(turn: ClaudeTurn, environment: Mapping[str, str]) -> str:
    binary = _binary(environment)
    if not turn.prompt.is_file():
        print(f"claude_worker: prompt file not found: {turn.prompt}", file=sys.stderr)
        raise _LaunchFailed(2)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", turn.name):
        print(f"claude_worker: invalid worker name '{turn.name}'.", file=sys.stderr)
        raise _LaunchFailed(2)
    return binary


def _stop_unpublished(turn: ClaudeTurn, binary: str, identity: str, environment: Mapping[str, str]) -> None:
    try:
        stopped = subprocess.run([binary, "stop", identity], env=environment, check=False)
        if stopped.returncode:
            print(f"staff: {turn.name}: {identity}: cleanup unproved", file=sys.stderr)
    except OSError:
        print(f"staff: {turn.name}: {identity}: cleanup unproved", file=sys.stderr)


def _banner_identity(banner: str) -> str:
    return next((match.group() for line in banner.splitlines() if "backgrounded" in line
                 if (match := re.search(r"\b[0-9a-f]{8}\b", line))), "")


def _prepare_launch(turn: ClaudeTurn, environment: dict[str, str], *,
                    member: staff.StaffRow | staff.StaffId | member_launch.LaunchWithoutStaff,
                    kind: member_launch.WorkerStaffKind,
                    ) -> PreparedClaudeLaunch:
    role: staff.KnownWorkerRole | staff.WorkerRoleUnknown = staff.WorkerRoleUnknown()
    if turn.role in staff.WORKER_ROLES:
        role = staff.KnownWorkerRole(turn.role)
    elif turn.role:
        print(f"claude_worker: {turn.role}: unknown worker role", file=sys.stderr)
        raise _LaunchFailed(1)
    model = ""
    configuration: models_registry.LaunchModelConfiguration | models_registry.FreshLaunchConfiguration = (
        models_registry.FRESH_LAUNCH_CONFIGURATION)
    try:
        test_role = kind == "test_worker"
        if isinstance(role, staff.KnownWorkerRole):
            configuration = models_registry.launch_snapshot(environment)
            configured = member_launch.worker_launch(role.value, "claude", member=member, name=turn.name, kind=kind,
                                                     configuration=configuration)
            label = configured.account.label
            model = configured.model
        elif test_role:
            label = moves.test_member_account("showrunners").label
        else:
            label = ""
        if label:
            account = accounts.prepare_claude_launch(label, resume=False)
            for key in account.remove:
                _ = environment.pop(key, None)
            environment.update(account.variables)
        else:
            selected = accounts.account_for_unscoped_launch(environment, workers=turn.workers)
            if isinstance(selected, accounts.NamedAccount):
                environment["CLAUDE_CONFIG_DIR"] = str(selected.dir)
                environment["CLAUDE_CODE_REMOTE_MEMORY_DIR"] = str(Path.home() / ".claude")
            else:
                for name in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_REMOTE_MEMORY_DIR"):
                    _ = environment.pop(name, None)
    except (OSError, ValueError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise _LaunchFailed(1) from error
    _ = environment.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
    for name in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_REMOTE_MEMORY_DIR", "CLAUDE_CODE_OAUTH_TOKEN"):
        _ = os.environ.pop(name, None)
        if name in environment:
            os.environ[name] = environment[name]
    loaded = nix_env.ensure(turn.cwd, base_env=environment)
    if isinstance(loaded, nix_env.Refused):
        print(loaded.reason, file=sys.stderr)
        raise _LaunchFailed(1)
    if isinstance(configuration, models_registry.FreshLaunchConfiguration):
        configuration = models_registry.optional_launch_snapshot(loaded.env)
    if isinstance(role, staff.WorkerRoleUnknown):
        model = turn.model
    if model and not isinstance(configuration, models_registry.UnreadableLaunchModelConfiguration):
        model = models_registry.claude_model(model, configuration.environment(loaded.env))
    window = models_registry.compact_window_arguments(
        "worker", configuration=configuration, instance=turn.staff_id,
        worker_kind=role.value if isinstance(role, staff.KnownWorkerRole) else "")
    return PreparedClaudeLaunch(model, environment, loaded, tuple(window), role, test_role)


def prepare_launch(turn: ClaudeTurn, *, member: staff.StaffRow | None = None) -> PreparedClaudeLaunch | NotDelivered:
    """Read the launch configuration before assign writes its records."""
    with _environment(turn) as environment:
        try:
            if member is None:
                allowed, kind = _admit_worker(turn)
                if isinstance(allowed.slot, worker_admission.ExistingWorkerSlot):
                    member = allowed.slot.row
            else:
                kind = _worker_kind(member.kind)
            owner: staff.StaffRow | staff.StaffId | member_launch.LaunchWithoutStaff = member_launch.LAUNCH_WITHOUT_STAFF
            if member is not None:
                owner = member if kind == "test_worker" else member.id
            return _prepare_launch(turn, environment, member=owner, kind=kind)
        except worker_admission.AdmissionRefused as error:
            print(f"ERROR: {error}", file=sys.stderr)
            return NotDelivered(1)
        except _LaunchFailed as error:
            return NotDelivered(error.code)


def _admit_worker(turn: ClaudeTurn) -> tuple[worker_admission.WorkerStartAllowed, member_launch.WorkerStaffKind]:
    try:
        record = staff.snapshot()
    except (OSError, ValueError) as error:
        raise worker_admission.AdmissionRefused(f"staff: {turn.name}: not opened: {error}".replace("\n", " ")) from error
    with staff.supplied_snapshot(record):
        allowed = worker_admission.admit(turn.name, turn.run, reference=turn.staff_id)
    if isinstance(allowed.slot, worker_admission.ExistingWorkerSlot):
        kind = allowed.slot.row.kind
    else:
        parent = record.by_id(allowed.parent)
        kind = staff.admission_kind("worker", allowed.name, parent_kind=parent.kind if parent is not None else "unit")
    return allowed, _worker_kind(kind)


def _worker_kind(kind: staff.Kind) -> member_launch.WorkerStaffKind:
    if kind not in ("worker", "test_worker"):
        raise worker_admission.AdmissionRefused("the admitted row is not a worker")
    return kind


def _start(turn: ClaudeTurn, binary: str, environment: dict[str, str],
           member: session_folder.Member | NewWorkerFolderOwner,
           launch: PreparedClaudeLaunch | ClaudeLaunchPreparation, *,
           kind: member_launch.WorkerStaffKind,
           ) -> BackgroundClaudeStart:
    staff_id = staff.StaffId(member.id) if isinstance(member, session_folder.Member) else member_launch.LAUNCH_WITHOUT_STAFF
    if isinstance(launch, ClaudeLaunchPreparation) or launch.test_role != (kind == "test_worker"):
        launch = _prepare_launch(turn, environment, member=staff_id, kind=kind)
    prepared = launch
    environment.update(prepared.environment)
    loaded = prepared.loaded
    settings = {name: value for name, value in loaded.env.items()
                if not name.startswith(("HERDR_", "CODEX_", "CLAUDE_CODE_MESSAGING_"))
                and name not in {"CLAUDE_CODE_BRIDGE_SESSION_ID", "TMUX", "TMUX_PANE"}}
    settings.update({name: "" for name in environment if name not in loaded.env and name != "CONF_DIR"})
    settings.update({name: environment.get(name, "") for name in
                     ("UNIT_RUN_DIR", "UNIT_TEAM_ROLE", "MODELS_CONFIG_FILE")})
    if isinstance(prepared.role, staff.KnownWorkerRole) or prepared.test_role:
        for name in accounts.ACCOUNT_LAUNCH_VARIABLES:
            _ = settings.pop(name, None)
    else:
        settings.update({name: environment[name] for name in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_REMOTE_MEMORY_DIR")
                         if name in environment})
    _ = settings.pop("CLAUDE_CODE_CHILD_SESSION", None)
    conversation = session_folder.claude_launch([])
    fresh = member is NewWorkerFolderOwner.PENDING_ADMISSION
    owner = session_folder.Member(conversation.session_id, turn.name) if fresh else member
    pending: session_folder.PendingWorkerFolder | WorkerFolderPublication = WorkerFolderPublication.NO_PENDING_FOLDER
    try:
        with (tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as output,
              session_folder.prepare_launch(conversation, models_registry.agent_environment(loaded.env),
                                            turn.cwd, member=owner) as folder):
            start_env = folder.copy()
            if fresh and session_folder.FOLDER_ENV in start_env:
                pending = session_folder.PendingWorkerFolder(Path(start_env["TMPDIR"]), conversation.session_id)
            for name in ("TMPDIR", session_folder.FOLDER_ENV):
                if name in start_env:
                    settings[name] = start_env[name]
                elif session_folder.FOLDER_ENV in loaded.env:
                    _ = settings.pop(name, None)
            arguments = ["--bg", *conversation.arguments, "--name", turn.name, "--dangerously-skip-permissions", "--settings",
                         json.dumps({"sandbox": {"enabled": False}, "env": models_registry.agent_environment(settings)})]
            if isinstance(prepared.role, staff.WorkerRoleUnknown):
                if prepared.model:
                    arguments += ["--model", prepared.model]
                if turn.effort:
                    arguments += ["--effort", turn.effort]
            arguments += prepared.compact_window
            for name in ("UNIT_RUN_DIR", "UNIT_TEAM_ROLE", "UNIT_RESOLVES_ROUND", "CLAUDE_CODE_CHILD_SESSION"):
                _ = start_env.pop(name, None)
            if isinstance(loaded, nix_env.Loaded):
                start_env["NIX_ENV_ENVRC"] = str(loaded.envrc.resolve())
            else:
                _ = start_env.pop("NIX_ENV_ENVRC", None)
            if isinstance(staff_id, str):
                start_env["STAFF_ID"] = staff_id
            command = accounts.prepared_worker_exec_command(prepared.role, binary, arguments, kind=kind)
            process = subprocess.Popen(command, cwd=turn.cwd, env=start_env,
                                       stdout=output, stderr=subprocess.STDOUT)
            try:
                _ = process.wait()
            except BaseException:
                _ = process.wait()
                _ = output.seek(0)
                identity = _banner_identity(output.read())
                if identity:
                    _stop_unpublished(turn, binary, identity, environment)
                raise
            _ = output.seek(0)
            banner = output.read()
    except OSError as error:
        banner = str(error)
    identity = _banner_identity(banner)
    if not identity:
        _ = turn.log.write_text(banner + ("" if banner.endswith("\n") else "\n"))
        print("claude_worker: could not start a background session; banner follows.", file=sys.stderr)
        print(banner, file=sys.stderr)
        raise _LaunchFailed(1)
    return BackgroundClaudeStart(identity, pending)


def _registered(identity: str, seconds: int) -> str:
    deadline = time.monotonic() + seconds
    while True:
        registry = sessions.read_registry()
        if registry.unreadable:
            raise worker_admission.AdmissionRefused("staff: registry is incomplete; native identity not published")
        found = [item.record for item in registry.entries
                 if item.record["sessionId"].startswith(identity) and sessions.running_session(item.record)]
        remaining = worker_lifecycle.effective_deadline(deadline) - time.monotonic()
        if found or remaining <= 0:
            break
        time.sleep(min(0.1, remaining))
    if len(found) != 1:
        raise worker_admission.AdmissionRefused("staff: backend has no unique live registry identity")
    if staff.runtime_id(found[0]["pid"]) != found[0]["sessionId"]:
        raise worker_admission.AdmissionRefused("staff: Claude process changed during publication")
    return found[0]["sessionId"]


def _transcript_count(native_id: str) -> int:
    paths = sessions.transcript_locations(native_id)
    count = 0
    if paths:
        try:
            with open_transcript(paths[0]) as stream, TextIOWrapper(stream) as text:
                lines = text.read().splitlines()
            for line in lines:
                try:
                    row = cast(object, json.loads(line))
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                record = cast(dict[str, object], row)
                message = record.get("message")
                if (record.get("type") == "assistant" and isinstance(message, dict)
                        and cast(dict[str, object], message).get("stop_reason") in ("end_turn", "stop_sequence")):
                    count += 1
        except OSError:
            pass
    return count


def _deliver(turn: ClaudeTurn, native_id: str, environment: Mapping[str, str]) -> None:
    if turn.role:
        try:
            agents_log.append(native_id, cast(agents_log.Role, turn.role), None, datetime.now(timezone.utc))
        except Exception as error:
            print("agents_log: " + " ".join(str(error).splitlines()), file=sys.stderr)
    script = environment.get("CLAUDE_WORKER_SEND_SCRIPT") or str(session_send.SEND_SCRIPT)
    result = subprocess.run(session_send.send_argv("--to", f"session:{native_id}", "--from", "launcher",
                             "--file", str(turn.prompt), send_script=Path(script), python_interpreter=session_send.PYTHON_LAUNCHER,
                             urgent=False),
                            env=environment, text=True, stdout=subprocess.PIPE, check=False)
    if result.returncode:
        raise _LaunchFailed(2)
    if not send_result.delivered_or_kept(result.returncode, result.stdout, accept_skipped=True):
        print(f"claude_worker: opening prompt was not delivered: {result.stdout.strip()}", file=sys.stderr)
        raise _LaunchFailed(2)


def open_worker(turn: ClaudeTurn, *,
                launch: PreparedClaudeLaunch | ClaudeLaunchPreparation = ClaudeLaunchPreparation.AT_START) -> Delivered | Unchanged | NotDelivered:
    """Publish a worker before delivering its assignment."""
    with _environment(turn) as environment:
        binary = ""
        created = ""
        pending: session_folder.PendingWorkerFolder | WorkerFolderPublication = WorkerFolderPublication.NO_PENDING_FOLDER
        published = False
        delivered: Delivered | Unchanged = Unchanged()
        prepared = turn
        try:
            binary = _validate(turn, environment)
            allowed, kind = _admit_worker(turn)
            member = (session_folder.Member(str(allowed.slot.row.id), turn.name)
                      if isinstance(allowed.slot, worker_admission.ExistingWorkerSlot)
                      else NewWorkerFolderOwner.PENDING_ADMISSION)
            request = worker_admission.assignment_id(turn.prompt)
            register_seconds = conf.read("direct").whole("claude_worker_register_wait_secs")

            def start(handoff: worker_admission.FamilyHandoff) -> str:
                nonlocal created, pending, prepared
                if isinstance(handoff, worker_admission.TranscriptHandoff):
                    opening = turn.run / f"{allowed.lock_reference}.opening.md"
                    _ = opening.write_text(handoff.opening(turn.prompt.read_text()))
                    prepared = replace(turn, prompt=opening)
                starting = prepared
                if (not starting.role and isinstance(allowed.slot, worker_admission.ExistingWorkerSlot)
                        and isinstance(allowed.slot.row.role, staff.KnownWorkerRole)):
                    starting = replace(starting, role=allowed.slot.row.role.value)
                started = _start(starting, binary, environment, member, launch, kind=kind)
                created, pending = started.short_id, started.folder
                return _registered(created, register_seconds)

            def dispatch(worker: worker_admission.PublishedWorker) -> worker_admission.SwitchState:
                nonlocal published, prepared, delivered
                published = True
                if isinstance(pending, session_folder.PendingWorkerFolder):
                    pending.publish(worker.row.id, worker.row.current_session)
                if not created:
                    if worker_admission.dispatch_record(allowed.run, allowed.name, report_anomaly=False).state is worker_admission.SwitchState.DISPATCH_IN_FLIGHT:
                        entries = worker_admission.conversation_entries(worker.row, staff.ClaudeBackend(), set())
                        torn = False
                        for entry in entries:
                            if isinstance(entry, worker_admission.TornTranscriptRecord):
                                torn = True
                            elif entry.startswith("user:\n") and entry.endswith(turn.prompt.read_text()):
                                print("unchanged")
                                return worker_admission.SwitchState.ASSIGNMENT_ACCEPTED
                        if torn:
                            raise worker_admission.AdmissionRefused("Claude prompt delivery is unknown: transcript has a torn JSON line; resend refused")
                    if isinstance(worker.handoff, worker_admission.TranscriptHandoff):
                        opening = turn.run / f"{allowed.lock_reference}.opening.md"
                        _ = opening.write_text(worker.handoff.opening(turn.prompt.read_text()))
                        prepared = replace(turn, prompt=opening)
                before = TurnsNotCounted() if created else _transcript_count(worker.row.current_session)
                worker_admission.record_dispatch(allowed, request, worker_admission.SwitchState.DISPATCH_IN_FLIGHT,
                                                 expected_request=request)
                if turn.role in staff.WORKER_ROLES and worker.row.role != staff.KnownWorkerRole(turn.role):
                    try:
                        _ = staff.set_worker_role(worker.row.id, staff.KnownWorkerRole(turn.role))
                    except (OSError, staff.StaffNotFound, staff.StaffRefused) as error:
                        print(f"anomaly: {worker.row.id}: {' '.join(str(error).splitlines())}", file=sys.stderr)
                _deliver(prepared, worker.row.current_session, environment)
                delivered = Delivered(worker.row.current_session, before, dict(environment))
                return worker_admission.SwitchState.ASSIGNMENT_ACCEPTED

            _ = worker_admission.switch_worker(allowed, "claude", start=start, dispatch=dispatch,
                                               cleanup=lambda identity: worker_admission.NoDestinationToStop(), request=request)
            return delivered
        except _LaunchFailed as error:
            return NotDelivered(error.code)
        except (worker_admission.AdmissionRefused, staff.StaffUnreadable, staff.StaffRefused, OSError) as error:
            print(str(error), file=sys.stderr)
            return NotDelivered(2)
        finally:
            if created and not published:
                _stop_unpublished(turn, binary, created, environment)


def follow_up(turn: ClaudeTurn, native_id: str) -> Delivered | NotDelivered:
    """Count completed replies before delivering the next assignment."""
    with _environment(turn) as environment:
        try:
            _ = _validate(turn, environment)
            before = _transcript_count(native_id)
            _deliver(turn, native_id, environment)
            return Delivered(native_id, before)
        except _LaunchFailed as error:
            return NotDelivered(error.code)


def _status(binary: str, identity: str, environment: Mapping[str, str]) -> str:
    try:
        result = subprocess.run([binary, "agents", "--json"], env=environment, capture_output=True, text=True, check=False)
        rows = cast(list[dict[str, str]], json.loads(result.stdout))
        for row in rows:
            if row.get("id") == identity:
                state = row.get("state", "")
                return row.get("status") or {"working": "busy", "done": "idle", "blocked": "idle"}.get(state, state or "unknown")
        return "gone"
    except (OSError, ValueError, TypeError, AttributeError):
        return ""


def _refresh_log(turn: ClaudeTurn, binary: str, identity: str, environment: Mapping[str, str]) -> None:
    temporary = Path(str(turn.log) + ".tmp")
    try:
        with temporary.open("w") as output:
            result = subprocess.run([binary, "logs", identity], env=environment, stdout=output,
                                    stderr=subprocess.DEVNULL, check=False)
        if not result.returncode:
            _ = temporary.replace(turn.log)
    except OSError:
        pass


def _summary(turn: ClaudeTurn) -> None:
    if turn.summary.exists() and turn.summary.stat().st_size:
        return
    try:
        text = turn.log.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        text = ""
    if text:
        plain = re.sub(r"\x1b\].*?(?:\x07|\x1b\\|\Z)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[ -/]*[0-~]", "", text, flags=re.DOTALL)
        tail = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", plain)[-4000:]
        if tail.strip():
            _ = turn.summary.write_text(tail, encoding="utf-8")
    if not turn.summary.exists() or not turn.summary.stat().st_size:
        _ = turn.summary.write_text(f"The background agent {turn.name} produced no summary.\n")


def wait_for_turn(turn: ClaudeTurn, delivered: Delivered) -> int:
    """Read native state and logs until the delivered turn finishes."""
    with _environment(replace(turn, env=delivered.launch_environment or turn.env)) as environment:
        binary = _binary(environment)
        seconds = float(environment.get("UNIT_WORKER_POLL_SECS") or conf.read("direct").text("claude_worker_poll_secs"))
        identity = delivered.native_id[:8]
        seen_busy = False
        while True:
            status = _status(binary, identity, environment)
            _refresh_log(turn, binary, identity, environment)
            if status in ("busy", "shell", "prompting"):
                seen_busy = True
            elif status == "idle":
                if isinstance(delivered.turns_before, int):
                    if _transcript_count(delivered.native_id) > delivered.turns_before:
                        break
                elif seen_busy:
                    break
            elif status == "gone":
                if isinstance(delivered.turns_before, int):
                    print(f"claude_worker: {turn.name} vanished after delivery", file=sys.stderr)
                    return 1
                break
            time.sleep(seconds)
        _refresh_log(turn, binary, identity, environment)
        _summary(turn)
        return 0

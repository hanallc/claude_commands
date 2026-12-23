#!/usr/bin/env python3
"""Run an event's Python hooks in registration order in forked children.

Claude runs separate matching hooks in parallel without a documented order.
This dispatcher deliberately uses settings order. Exit 2 wins, discards stdout,
and joins only exit-2 stderr with a blank line. Otherwise we exit 0 and merge
successful JSON objects: permission precedence is deny > defer > ask > allow;
only winning permission reasons join with blank lines. Context joins with blank
lines, system messages with newlines. Any continue:false wins (its stop reasons
join with newlines); PostToolUse/Stop block wins (block reasons join with blank
lines). Unknown keys keep their first value. Two updatedInput values keep the
first and add a system message naming the conflicting hooks.

The docs do not specify how simultaneous stderr, permission reasons,
systemMessage, continue:false/stopReason, decision:block/reason, updatedInput,
or unknown keys combine. These ordering, joining and first-value rules are our
explicit policy for those gaps. Every additionalContext remains available.
Nonblank non-JSON stdout is copied to debug stderr and dropped; invalid JSON or
nonzero/non-2 exit also adds a hook-error system message, since a single exit 0
cannot reproduce separate transcript hook-error notices. Known JSON fields are
validated before merging; a malformed document contributes only its error.
Error messages retain the hook's whole stripped stderr (including traceback),
or "exit N" when stderr is blank. A timeout discards all output and decisions.
With no JSON and no errors, stdout stays empty.

Each child inherits the dispatcher's imports. The copy policy child calls its
loaded entry point. Other children load their hooks
as fresh __main__ modules through importlib's bytecode cache. Each child
isolates its streams, file descriptors, argv, environment, cwd, and signals.
The parent enforces the hook deadline independently of alarms in the child.
The settings.json timeout covers the largest sum of matching hook budgets.
PreToolUse reserves part of its 30-second overhead for the procfd guard.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import gc
import importlib.util
import io
import json
import math
import os
import re
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, NoReturn, TextIO, TypedDict, cast
from scripts.production.development_roles import base_kind, is_test_kind

if TYPE_CHECKING:
    from scripts.production import staff

DISPATCH_OVERHEAD_SECONDS = 30
HOOK_SETUP_SECONDS = DISPATCH_OVERHEAD_SECONDS / 3
PROCFD_GUARD_TIMEOUT_SECONDS = 5
PRE_TOOL_USE_OVERHEAD_SECONDS = DISPATCH_OVERHEAD_SECONDS - PROCFD_GUARD_TIMEOUT_SECONDS


@dataclass(frozen=True, kw_only=True)
class HookBehavior:
    resolve_timeout_in_child: bool = False


@dataclass(frozen=True)
class HookSpec(HookBehavior):
    filename: str
    matcher: str | None
    timeout: float = 600


@dataclass(frozen=True)
class CopyPolicyHook(HookBehavior):
    """The combined copy/scratch front, with a budget read at dispatch time."""

    resolve_timeout_in_child: bool = True
    filename: str = "../copies/copy_guard.py"
    matcher: str = "Bash|Write|NotebookEdit"

    @property
    def timeout(self) -> float:
        from scripts.copies.copy_guard import hook_timeout
        return hook_timeout()


HookRegistration = HookSpec | CopyPolicyHook


@dataclass(frozen=True)
class HookResult:
    filename: str
    exit_code: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class DispatchResult:
    exit_code: int
    stdout: str
    stderr: str


SHARED_SHELL_CHECKS = (
    HookSpec("pre-tool-use-heredoc-guard.py", "Bash"),
    HookSpec("pre-tool-use-tool-output-read.py", "Bash"),
    HookSpec("pre-tool-use-procfd-guard.py", "Bash", PROCFD_GUARD_TIMEOUT_SECONDS),
    HookSpec("pre-tool-use-showrunner-move-guard.py", "Bash"),
    HookSpec("pre-tool-use-change-review-gate.py", "Bash"),
    HookSpec("pre-tool-use-checkpoint-doc-gate.py", "Bash"),
    HookSpec("pre-tool-use-git-guard.py", "Bash", 10),
)
TRANSCRIPT_GUARD = HookSpec("pre-tool-use-transcript-guard.py", "Bash|Write|Edit|MultiEdit|NotebookEdit", 10)
PRE_TOOL_USE = (
    *SHARED_SHELL_CHECKS,
    TRANSCRIPT_GUARD,
    CopyPolicyHook(),
)
POST_TOOL_USE = (
    HookSpec("post-tool-use-basedpyright.py", "Edit|MultiEdit|Write"),
    HookSpec("post-tool-use-fn-length.py", "Edit|MultiEdit|Write"),
    HookSpec("post-tool-use-context-usage.py", None),
    HookSpec("post-tool-use-push-delivered.py", "PushNotification"),
    HookSpec("post-tool-use-sendmessage-miss.py", "SendMessage"),
    HookSpec("post-tool-use-self-edit-watch.py", "Edit|MultiEdit|Write", 60),
)
STOP = (
    HookSpec("compaction-marker-clear.py", None, 10),
    HookSpec("stop-conversation-pause.py", None),
    HookSpec("stop-context-deferral.py", None, 10),
    HookSpec("herdr_tab_title.py", None),
)
CODEX_START = (
    HookSpec("session-start-pane-record.py", None, 10),
    HookSpec("session-start-review-hold.py", None, 10),
    HookSpec("session-start-direct-resume.py", None, 10),
    HookSpec("showrunner-compaction.py", None, 10),
)
EVENTS = {"pre_tool_use": PRE_TOOL_USE, "post_tool_use": POST_TOOL_USE, "stop": STOP}
# Codex runs the transcript guard as its own handler for every account (codex_hooks.py), not through this event.
CODEX_EVENTS = {"codex_pre_tool_use": ("pre_tool_use", SHARED_SHELL_CHECKS)}
HOOKS = Path(__file__).resolve().parent
COPY_POLICY_PATH = (HOOKS / CopyPolicyHook.filename).resolve()


class ToolEventPayload(TypedDict, total=False):
    tool_name: str


class HookEventIdentity(TypedDict):
    hookEventName: str


class HookSpecificOutput(HookEventIdentity, total=False):
    permissionDecision: str
    permissionDecisionReason: str
    updatedInput: dict[str, object]
    additionalContext: str
    classifierContext: str


HookOutput = TypedDict("HookOutput", {
    "hookSpecificOutput": HookSpecificOutput,
    "additionalContext": str,
    "systemMessage": str,
    "continue": bool,
    "suppressOutput": bool,
    "terminalSequence": str,
    "stopReason": str,
    "decision": str,
    "reason": str,
}, total=False)


class HookDeadlineExpired(Exception):
    """The parent did not receive the hook result within its budget."""


class InvalidHookOutput(ValueError):
    """The output does not match the event's hook fields."""


def _execute(path: Path) -> None:
    if path == COPY_POLICY_PATH:
        from scripts.copies.copy_guard import main as copy_policy_main
        copy_policy_main()
        return
    specification = importlib.util.spec_from_file_location("__main__", path)
    if specification is None or specification.loader is None:
        raise ImportError(f"cannot load hook: {path}")
    module = importlib.util.module_from_spec(specification)
    previous = sys.modules["__main__"]
    sys.modules["__main__"] = module
    try:
        specification.loader.exec_module(module)
    finally:
        sys.modules["__main__"] = previous


def _exception_status(error: BaseException, stderr: TextIO) -> int:
    if isinstance(error, SystemExit):
        if error.code is None:
            return 0
        if isinstance(error.code, int):
            return error.code
        print(error.code, file=stderr)
    else:
        traceback.print_exc(file=stderr)
    return 1


def _capture_hook(path: Path, payload: str, prepare: Callable[[], None]) -> HookResult:
    exit_code = 0
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as stdout, \
            tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as stderr, \
            io.TextIOWrapper(io.BytesIO(payload.encode("utf-8")), encoding="utf-8") as stdin:
        # A hook can close its streams. Keep the capture files open to read the result.
        hook_stdout = os.fdopen(os.dup(stdout.fileno()), "w", encoding="utf-8", errors="replace")
        hook_stderr = os.fdopen(os.dup(stderr.fileno()), "w", encoding="utf-8", errors="replace")
        _ = os.dup2(stdout.fileno(), 1)
        _ = os.dup2(stderr.fileno(), 2)
        sys.stdin, sys.stdout, sys.stderr = stdin, hook_stdout, hook_stderr
        sys.argv = [str(path)]
        try:
            prepare()
            _execute(path)
        except BaseException as error:
            exit_code = _exception_status(error, stderr)
        finally:
            for stream in (hook_stdout, hook_stderr):
                with suppress(Exception):
                    stream.close()
        _ = stdout.seek(0)
        _ = stderr.seek(0)
        return HookResult(path.name, exit_code, stdout.read(), stderr.read())


def _write_frame(output: BinaryIO, value: object) -> None:
    _ = output.write(json.dumps(value).encode("ascii") + b"\n")
    output.flush()


def _report_hook(path: Path, payload: str, output: BinaryIO,
                 timeout: float | Callable[[], float], setup_deadline: float) -> NoReturn:
    def prepare() -> None:
        if callable(timeout):
            try:
                seconds = timeout()
            except BaseException:
                _write_frame(output, setup_deadline)
                raise
            _write_frame(output, time.monotonic() + seconds)

    try:
        result = _capture_hook(path, payload, prepare)
        _write_frame(output, [result.exit_code, result.stdout, result.stderr])
    except BaseException:
        os._exit(1)
    os._exit(0)


def _read_hook_report(descriptor: int, deadline: float, pending: bytearray) -> bytearray | None:
    end = pending.find(b"\n")
    with selectors.DefaultSelector() as selector:
        _ = selector.register(descriptor, selectors.EVENT_READ)
        while end < 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise HookDeadlineExpired()
            block = os.read(descriptor, 65536)
            if not block:
                return None
            end = block.find(b"\n")
            if end >= 0:
                end += len(pending)
            pending.extend(block)
    report = pending[:end]
    del pending[:end + 1]
    return report


def run_hook(path: Path, payload: str, timeout: float | Callable[[], float] = 600) -> HookResult:
    """Execute a child and keep its report if it arrives within the budget."""
    path = path.resolve()
    deadline = time.monotonic() + (HOOK_SETUP_SECONDS if callable(timeout) else timeout)
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as input_pipe, os.fdopen(writer, "wb") as output_pipe:
        pid = os.fork()
        if pid == 0:
            input_pipe.close()
            _report_hook(path, payload, output_pipe, timeout, deadline)
        report: bytearray | None = None
        try:
            output_pipe.close()
            pending = bytearray()
            if callable(timeout):
                budget = _read_hook_report(reader, deadline, pending)
                if budget is not None:
                    child_deadline = cast(object, json.loads(budget))
                    if not isinstance(child_deadline, (int, float)) or isinstance(child_deadline, bool) or not math.isfinite(child_deadline):
                        raise ValueError("Invalid hook deadline.")
                    report = _read_hook_report(reader, child_deadline, pending)
            else:
                report = _read_hook_report(reader, deadline, pending)
            if report is not None:
                code, stdout, stderr = cast(tuple[object, object, object], json.loads(report))
                if type(code) is not int or not isinstance(stdout, str) or not isinstance(stderr, str):
                    raise ValueError("Invalid hook result.")
                return HookResult(path.name, code, stdout, stderr)
        except HookDeadlineExpired:
            return HookResult(path.name, 0, "", "")
        except (TypeError, ValueError, RecursionError, OverflowError):
            return HookResult(path.name, 1, "", "Invalid hook report.")
        finally:
            if not report:
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            _, status = os.waitpid(pid, 0)
    code = os.waitstatus_to_exitcode(status)
    return HookResult(path.name, 128 - code if code < 0 else code, "", "")


def _mapping(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _valid_fields(document: dict[str, object], strings: Sequence[str],
                  booleans: Sequence[str] = ()) -> bool:
    return (all(isinstance(document[key], str) for key in strings if key in document)
            and all(isinstance(document[key], bool) for key in booleans if key in document))


def _valid_output(document: dict[str, object], event: str) -> bool:
    """Reject the entire hook document when a documented field is malformed.

    Unknown extension keys retain their JSON values. Tool output replacement
    fields also accept arbitrary JSON: their tool-specific schema is unavailable
    here. The deprecated top-level decision value "approve" remains accepted.
    """
    if not _valid_fields(document, ("additionalContext", "systemMessage", "stopReason",
                                    "reason", "decision", "terminalSequence"),
                         ("continue", "suppressOutput")):
        return False
    if "decision" in document and document["decision"] not in ("approve", "block"):
        return False
    if "hookSpecificOutput" not in document:
        return True
    value = document["hookSpecificOutput"]
    if not isinstance(value, dict):
        return False
    specific = _mapping(cast(object, value))
    expected_event = {"pre_tool_use": "PreToolUse", "post_tool_use": "PostToolUse", "stop": "Stop",
                      "session_start": "SessionStart"}
    if specific.get("hookEventName") != expected_event.get(event):
        return False
    if not _valid_fields(specific, ("hookEventName", "permissionDecision", "permissionDecisionReason",
                                   "additionalContext", "classifierContext")):
        return False
    if "permissionDecision" in specific and specific["permissionDecision"] not in ("allow", "ask", "defer", "deny"):
        return False
    return "updatedInput" not in specific or isinstance(specific["updatedInput"], dict)


def _reject_json_constant(value: str) -> NoReturn:
    raise ValueError(f"invalid JSON constant: {value}")


def _read_hook_output(stdout: str, event: str) -> dict[str, object]:
    loaded = cast(object, json.loads(stdout, parse_constant=_reject_json_constant))
    if not isinstance(loaded, dict):
        raise InvalidHookOutput()
    document = _mapping(cast(HookOutput, cast(object, loaded)))
    if not _valid_output(document, event):
        raise InvalidHookOutput()
    # Check that the JSON encoder accepts the values and depth.
    _ = json.dumps(document, allow_nan=False)
    return document


def _merge_fields(documents: Sequence[dict[str, object]]) -> dict[str, object]:
    merged: dict[str, object] = {}
    for document in documents:
        for key, value in document.items():
            _ = merged.setdefault(key, value)
    for key, separator in (("additionalContext", "\n\n"), ("systemMessage", "\n")):
        values = [str(document[key]) for document in documents if key in document]
        if values:
            merged[key] = separator.join(values)
    return merged


def _merge_permissions(specifics: Sequence[dict[str, object]], merged: dict[str, object]) -> None:
    ranks = {"allow": 0, "ask": 1, "defer": 2, "deny": 3}
    decisions = [item for item in specifics if item.get("permissionDecision") in ranks]
    if decisions:
        winner = max(decisions, key=lambda item: ranks[str(item["permissionDecision"])])["permissionDecision"]
        merged["permissionDecision"] = winner
        merged["permissionDecisionReason"] = "\n\n".join(
            str(item["permissionDecisionReason"]) for item in decisions
            if item["permissionDecision"] == winner and "permissionDecisionReason" in item)


def combine_results(event: str, results: Sequence[HookResult]) -> DispatchResult:
    """Combine script outcomes using the explicit policy in this module's docstring."""
    refusals = [result.stderr.rstrip("\n") for result in results if result.exit_code == 2]
    if refusals:
        return DispatchResult(2, "", "\n\n".join(refusals))
    documents: list[dict[str, object]] = []
    names: list[str] = []
    debug: list[str] = []
    for result in results:
        invalid = False
        document: dict[str, object] = {}
        if result.exit_code == 0 and result.stdout.strip():
            try:
                document = _read_hook_output(result.stdout, event)
            except InvalidHookOutput:
                invalid = True
            except (ValueError, RecursionError):
                invalid = True
                debug.append(result.stdout.rstrip("\n"))
        if result.exit_code != 0 or invalid:
            detail = result.stderr.strip() or f"exit {result.exit_code}"
            document = {"systemMessage": f"{result.filename} hook error: {detail}"}
        documents.append(document)
        names.append(result.filename)
    merged = _merge_fields(documents)
    specifics = [_mapping(item["hookSpecificOutput"]) for item in documents if "hookSpecificOutput" in item]
    if specifics:
        specific = _merge_fields(specifics)
        if event == "pre_tool_use":
            _merge_permissions(specifics, specific)
        merged["hookSpecificOutput"] = specific
        updates = [name for name, doc in zip(names, documents)
                   if "updatedInput" in _mapping(doc.get("hookSpecificOutput"))]
        if len(updates) > 1:
            conflict = f"updatedInput conflict: {', '.join(updates)}; keeping {updates[0]}"
            merged["systemMessage"] = "\n".join(
                [str(merged["systemMessage"]), conflict] if "systemMessage" in merged else [conflict])
    stopped = [item for item in documents if item.get("continue") is False]
    if stopped:
        merged["continue"] = False
        merged["stopReason"] = "\n".join(str(item["stopReason"]) for item in stopped if "stopReason" in item)
    blocked = [item for item in documents if item.get("decision") == "block"]
    if event in ("post_tool_use", "stop") and blocked:
        merged["decision"] = "block"
        merged["reason"] = "\n\n".join(str(item["reason"]) for item in blocked if "reason" in item)
    return DispatchResult(0, json.dumps(merged) if merged else "", "\n".join(debug))


def _shared_dependencies(hooks: Sequence[HookRegistration]) -> list[str]:
    filenames = {hook.filename for hook in hooks}
    modules: list[str] = []
    if CopyPolicyHook.filename in filenames:
        modules.extend(("scripts.copies.copy_guard", "scripts.copies.copies"))
    if filenames >= {"pre-tool-use-change-review-gate.py", "pre-tool-use-git-guard.py"}:
        modules.append("scripts.hooks.checkpoint_gate")
    if filenames >= {"stop-context-deferral.py", "herdr_tab_title.py"}:
        modules.append("scripts.lib.conf")
    if filenames >= {"stop-conversation-pause.py", "herdr_tab_title.py"}:
        modules.extend(("scripts.lib.script_prompts", "scripts.production.staff"))
    return modules


def _preload_shared_dependencies(modules: Sequence[str]) -> None:
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        for module in modules:
            # The hook still handles its normal import if preloading fails.
            with suppress(Exception):
                _ = importlib.import_module(module)
    finally:
        if gc_was_enabled:
            gc.enable()


@contextmanager
def _freeze_parent_heap() -> Generator[None]:
    """Keep child garbage collection from copying pages it inherits."""
    freeze_here = gc.get_freeze_count() == 0
    if freeze_here:
        gc.freeze()
    try:
        yield
    finally:
        if freeze_here:
            gc.unfreeze()


def _run_hooks(event: str, hooks: Iterable[HookRegistration], payload: str) -> DispatchResult:
    with _freeze_parent_heap():
        results: list[HookResult] = []
        for spec in hooks:
            timeout = (lambda spec=spec: spec.timeout) if spec.resolve_timeout_in_child else spec.timeout
            results.append(run_hook(HOOKS / spec.filename, payload, timeout))
    return combine_results(event, results)


def _approved_hooks(hooks: Sequence[HookRegistration],
                    control: socket.socket) -> Generator[HookRegistration]:
    control.setblocking(False)
    for spec in hooks:
        # The dispatcher sends no data after approval. EOF means it exited.
        try:
            _ = control.recv(1)
        except BlockingIOError:
            yield spec
        else:
            return


def _preloaded_dispatch(event: str, hooks: Sequence[HookRegistration],
                        payload: str, modules: Sequence[str]) -> DispatchResult:
    deadline = time.monotonic() + HOOK_SETUP_SECONDS
    parent, child = socket.socketpair()
    with parent, child, tempfile.TemporaryFile() as report:
        pid = os.fork()
        if pid == 0:
            parent.close()
            try:
                _preload_shared_dependencies(modules)
                child.sendall(b"1")
                # Wait for permission before a hook can change state.
                if child.recv(1):
                    result = _run_hooks(event, _approved_hooks(hooks, child), payload)
                    _write_frame(report, [result.exit_code, result.stdout, result.stderr])
            except BaseException:
                os._exit(1)
            os._exit(0)
        child.close()
        accepted = False
        try:
            parent.settimeout(max(0, deadline - time.monotonic()))
            if parent.recv(1) and time.monotonic() < deadline:
                accepted = parent.send(b"1") == 1
        except OSError:
            pass
        finally:
            if not accepted:
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            _, status = os.waitpid(pid, 0)
        if accepted:
            if status:
                return DispatchResult(1, "", "hook dispatcher worker failed")
            _ = report.seek(0)
            code, stdout, stderr = cast(tuple[int, str, str], json.load(report))
            return DispatchResult(code, stdout, stderr)
    return _run_hooks(event, hooks, payload)


def deny_tool(reason: str) -> NoReturn:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}))
    raise SystemExit(0)


def codex_shell_payload(fields: dict[str, object]) -> str:
    from scripts.hooks.transcript_guard import shell_command, working_folder

    inputs = _mapping(fields.get("tool_input"))
    command = shell_command(inputs.get("command"))
    if not command.strip():
        deny_tool("The shell tool check requires a command.")
    if runs_git_stash(command):
        deny_tool("The Git policy denies git stash.")
    cwd = fields.get("cwd")
    fields["cwd"] = str(working_folder(Path(cwd if isinstance(cwd, str) else os.getcwd()), inputs.get("workdir")))
    return json.dumps({**fields, "tool_input": {**inputs, "command": command}})


def runs_git_stash(command: str) -> bool:
    from scripts.hooks.checkpoint_gate import shell_commands, shell_text, without_redirections
    from scripts.hooks.git_guard import GIT_VALUE_OPTIONS, program_position

    try:
        segments = shell_commands(command)
    except ValueError:
        return re.search(r"\bgit\s+stash\b", command) is not None
    for segment in segments:
        words = without_redirections(segment.words)
        index = program_position(words)
        if index >= len(words) or shell_text(words[index]).rsplit("/", 1)[-1] != "git":
            continue
        index += 1
        while index < len(words):
            word = shell_text(words[index])
            if not word.startswith("-"):
                if word == "stash":
                    return True
                break
            index += 2 if word in GIT_VALUE_OPTIONS else 1
    return False


def codex_start(fields: dict[str, object]) -> DispatchResult:
    session = fields.get("session_id")
    if (fields.get("hook_event_name") != "SessionStart" or not isinstance(session, str) or not session
            or fields.get("source") not in ("startup", "resume", "clear", "compact")):
        return DispatchResult(0, "", "")
    modules = ["scripts.production.staff", "scripts.agents.worker_lifecycle"]
    if fields["source"] in ("compact", "resume"):
        modules.extend(("scripts.message.sessions", "scripts.lib.unit_runs"))
    payload = json.dumps({**fields, "native_family": "codex"})
    # Keep the dispatcher as the parent for the pane hook's ancestry check.
    _preload_shared_dependencies(modules)
    return _run_hooks("session_start", CODEX_START, payload)


def director_row(session: str) -> staff.StaffRow | None:
    """Find the staff row of a session that directs work as a unit or a showrunner."""
    from scripts.production import staff

    row = staff.local_by_current_session(session)
    return row if row is not None and base_kind(row.kind) in ("unit", "showrunner") else None


def live_director(payload: str) -> bool:
    """Check that a live unit or a live showrunner sent the hook input. A test member is not live."""
    session = (hook_input_fields(payload) or {}).get("session_id")
    try:
        row = director_row(session) if isinstance(session, str) and session else None
    except (OSError, ValueError) as error:
        print(f"Codex role hook: {error}", file=sys.stderr)
        return False
    return row is not None and not is_test_kind(row.kind)


def follow_new_codex_thread(payload: str, *, live_only: bool) -> None:
    """Bind a new thread to its director before the staff row decides which role hooks act."""
    if os.environ.get("HERDR_ENV") != "1":
        return
    from scripts.herdr import launch_records
    from scripts.production import staff

    try:
        record = launch_records.record_directory() / f"{os.environ.get('HERDR_SESSION') or 'default'}.json"
        if os.environ.get("HERDR_PANE_ID", "") not in launch_records.read_entries(record):
            # No launch made this pane, so no member can own it. The next import costs about 60 ms.
            return
        from scripts.hooks import staff_session_identity

        staff_session_identity.follow_codex_thread(hook_input_fields(payload) or {}, os.environ, live_only=live_only)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError, staff.StaffRefused, staff.StaffNotFound) as error:
        print(f"staff identity: {error}", file=sys.stderr)


def codex_role_prompt(fields: dict[str, object]) -> None:
    from scripts.hooks import conversation_pause as pause
    from scripts.hooks import prompt_steps
    from scripts.production import staff

    session, prompt = fields.get("session_id"), fields.get("prompt")
    if (fields.get("hook_event_name") != "UserPromptSubmit" or "agent_id" in fields
            or not isinstance(session, str) or not session or not isinstance(prompt, str)):
        return
    row = director_row(session)
    if row is None:
        return
    source = pause.prompt_source(prompt, pause.scheduled_senders, lambda: pause.read_scheduled_prompts(session))
    if source is pause.PromptSource.TYPED and prompt.partition("\n")[2].startswith("Sender native id: "):
        source = pause.PromptSource.PEER
    transcript = fields.get("transcript_path")
    submitted = prompt_steps.SubmittedPrompt(session, prompt, source, transcript if isinstance(transcript, str) else "")
    prompt_steps.record_arrival(submitted)
    record, now = staff.StaffSnapshot((row,)), pause.now_epoch()
    paused = isinstance(row.paused, staff.Paused)
    if not paused and isinstance(row.run, staff.OpenRun):
        from scripts.direct.progress_history import finish_turn_wait

        finish_turn_wait(row.run.path, session, source=source.name, prompt=prompt)
    prompt_steps.record_user(submitted, record, now)
    reply = pause.message_arrived(session, source, prompt, now, record=record)
    if not paused and source is pause.PromptSource.SCHEDULED:
        pause.consume_scheduled_prompt(session, prompt)
    context = prompt_steps.reply_context(reply)
    for command in (pause.RESUME_COMMAND, pause.KEEP_COMMAND):
        context = context.replace(command, 'CLAUDE_CODE_SESSION_ID="$CODEX_THREAD_ID" ' + command)
    # The shared Codex prompt hook (goal_card.py) gives the goal and the holds.
    prompt_steps.print_context("\n\n".join(filter(None, (context, prompt_steps.mac_context(submitted)))), reply)


def codex_stop_receipts() -> Path:
    from scripts.hooks.hook_budget import pause_state_root

    return pause_state_root() / "codex-stops"


def codex_stop_key(session: str, turn: str) -> str:
    import hashlib

    return hashlib.sha256(json.dumps([session, turn]).encode()).hexdigest()


def codex_stop_directory(root: Path, session: str) -> Path:
    import hashlib

    return root / hashlib.sha256(session.encode()).hexdigest()


def duplicate_codex_stop(session: str, turn: str) -> bool:
    root = codex_stop_receipts()
    key = codex_stop_key(session, turn)
    if (root / key).is_file():
        return True
    path = codex_stop_directory(root, session) / key
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as receipt:
            _ = receipt.write(turn + "\n")
    except FileExistsError:
        return True
    return False


def hook_input_fields(payload: str) -> dict[str, object] | None:
    try:
        fields = cast(object, json.loads(payload))
    except ValueError as error:
        print(f"hook dispatcher: invalid stdin JSON: {error}", file=sys.stderr)
        return None
    if not isinstance(fields, dict):
        print("hook dispatcher: stdin JSON must be an object", file=sys.stderr)
        return {}
    return cast(dict[str, object], fields)


def codex_session_end(fields: dict[str, object]) -> None:
    session = fields.get("session_id")
    if (fields.get("hook_event_name") != "SessionEnd" or "agent_id" in fields
            or not isinstance(session, str) or not session):
        return
    root = codex_stop_receipts()
    try:
        shutil.rmtree(codex_stop_directory(root, session))
    except FileNotFoundError:
        pass
    except OSError as error:
        print(f"Codex SessionEnd: {error}", file=sys.stderr)
    # Match the session against receipts from the old flat layout.
    for path in root.glob("*"):
        if not re.fullmatch("[0-9a-f]{64}", path.name) or path.is_symlink() or not path.is_file():
            continue
        try:
            turn = path.read_text(encoding="utf-8").removesuffix("\n")
            if path.name == codex_stop_key(session, turn):
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError) as error:
            print(f"Codex SessionEnd: {error}", file=sys.stderr)


def codex_stop(payload: str) -> DispatchResult:
    fields = hook_input_fields(payload)
    if fields is None:
        return DispatchResult(0, "", "")
    session = fields.get("session_id")
    if (fields.get("hook_event_name") != "Stop" or "agent_id" in fields
            or not isinstance(session, str) or not session):
        return DispatchResult(0, "", "")
    turn = fields.get("turn_id")
    pause_payload = payload
    active = bool(fields.get("stop_hook_active"))
    if isinstance(turn, str) and turn:
        if duplicate_codex_stop(session, turn):
            pause_fields = {**fields, "stop_hook_active": True}
            _ = pause_fields.pop("session_crons", None)
            pause_payload = json.dumps(pause_fields)
    elif not active:
        pause_payload = json.dumps({**fields, "stop_hook_active": True})
    with _freeze_parent_heap():
        return combine_results("stop", (
            run_hook(HOOKS / "stop-conversation-pause.py", pause_payload, 10),
            run_hook(HOOKS / "stop-direct-continue.py", payload, 10),
        ))


def main() -> NoReturn:
    # The live Codex homes serve each session on the machine. Only a live director gets the role hooks.
    live_only = sys.argv[2:] == ["directors"]
    if live_only or sys.argv[1:] == ["codex_role_start"]:
        payload = sys.stdin.read()
        if sys.argv[1] == "codex_role_start":
            follow_new_codex_thread(payload, live_only=live_only)
        if live_only and not live_director(payload):
            raise SystemExit(0)
        sys.argv, sys.stdin = sys.argv[:2], io.StringIO(payload)
    if sys.argv[1:] == ["codex_role_prompt"]:
        try:
            codex_role_prompt(_mapping(cast(object, json.load(sys.stdin))))
        except (OSError, ValueError, RuntimeError) as error:
            print(f"Codex role prompt: {error}", file=sys.stderr)
            raise SystemExit(1) from error
        raise SystemExit(0)
    if sys.argv[1:] == ["codex_role_start"]:
        fields = hook_input_fields(sys.stdin.read())
        emit_result(codex_start(fields) if fields is not None else DispatchResult(1, "", ""))
    if sys.argv[1:] == ["codex_stop"]:
        emit_result(codex_stop(sys.stdin.read()))
    if sys.argv[1:] == ["codex_session_end"]:
        codex_session_end(hook_input_fields(sys.stdin.read()) or {})
        raise SystemExit(0)
    if len(sys.argv) != 2 or (sys.argv[1] not in EVENTS and sys.argv[1] not in CODEX_EVENTS):
        print("usage: hook_dispatch.py <event>", file=sys.stderr)
        raise SystemExit(1)
    event = sys.argv[1]
    output_event, registered_hooks = CODEX_EVENTS[event] if event in CODEX_EVENTS else (event, EVENTS[event])
    payload = sys.stdin.read()
    try:
        parsed = _mapping(cast(object, json.loads(payload)))
    except ValueError:
        parsed = {}
    session = parsed.get("session_id")
    if event == "stop" and isinstance(session, str):
        from scripts.hooks import staff_start

        staff_start.record_hook_start(session, "claude")
    tool_name = cast(ToolEventPayload, cast(object, parsed)).get("tool_name", "")
    if event == "codex_pre_tool_use" and tool_name == "Bash":
        payload = codex_shell_payload(parsed)
    hooks = [spec for spec in registered_hooks if spec.matcher is None or re.fullmatch(spec.matcher, tool_name)]
    modules = _shared_dependencies(hooks)
    result = (_preloaded_dispatch(output_event, hooks, payload, modules) if modules
              else _run_hooks(output_event, hooks, payload))
    emit_result(result)


def emit_result(result: DispatchResult) -> NoReturn:
    if result.stdout:
        print(result.stdout)
    if result.stderr:
        print(result.stderr, file=sys.stderr)
    raise SystemExit(result.exit_code)


if __name__ == "__main__":
    main()

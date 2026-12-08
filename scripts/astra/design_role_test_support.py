"""Durable-role records shared by lifecycle, review and messaging regressions."""
from __future__ import annotations

import io
import json
import os
import shutil
import socket
import subprocess
import sys
import unittest
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from typing import Literal, cast, final, override
from unittest.mock import patch
from uuid import uuid4

from scripts.accounts import accounts
from scripts.agents import member_launch
from scripts.astra import design_roles
from scripts.direct import pass_record, progress_history
from scripts.direct.recorder_fixture import invoke_recorder
from scripts.herdr import herdr, worker_panes
from scripts.herdr.test_worker_panes import idle_transcript
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.test_models_registry import write_registry
from scripts.lint.memory_test_support import write_config_fixture
from scripts.production import fake_unit_host, staff
from scripts.production.staff_test_support import fixture_worker, unit_membership

_NOT_OPENED = design_roles.RoleNotOpened()
CHECKOUT = Path(__file__).resolve().parents[2]


def install_fixture_hooks(root: Path, *, native_codex: Path | None = None) -> dict[str, str]:
    """Install native registrations and trust in an isolated account."""
    from scripts.hooks.test_codex_hooks import STUB

    home = Path.home()
    codex = accounts.configured_launch_account(member_launch.worker_launch("astra-designer", "codex"))
    if not isinstance(codex, accounts.CodexWorkersAccount):
        raise ValueError("native hook installation requires a numbered Codex fixture account")
    codex_home, claude_home = codex.home, accounts.claude_account_dir("claude2")
    if not all(folder.resolve().is_relative_to(root.resolve()) for folder in (home, codex_home, claude_home)):
        raise ValueError("native hook installation requires private account paths")
    scripts = home / ".claude/scripts"
    scripts.parent.mkdir(parents=True, exist_ok=True)
    if not scripts.is_symlink() or scripts.resolve() != CHECKOUT / "scripts":
        scripts.symlink_to(CHECKOUT / "scripts", target_is_directory=True)
    config = Path(os.environ["CONF_DIR"])
    _ = write_config_fixture(config / "copies.conf", "guard_timeout_seconds=10\n")
    _ = write_config_fixture(config / "machines.conf")
    _ = write_config_fixture(config / "showrunner_write_guard.conf",
                             "policy_timeout_seconds=2\nreport_budget_seconds=0.1\nhook_io_overhead_seconds=5\n")
    executable = root / "native-hook-bin/codex"
    if native_codex is None:
        write_text_atomic(executable, STUB.replace("__PYTHON__", sys.executable))
        executable.chmod(0o700)
    else:
        executable = native_codex
    environment = {design_roles.PRIVATE_DESIGN_ROOT_ENV: str(root),
                   "CODEX_BIN": str(executable), "STUB_STATE": str(root / "native-hook-trust.json"),
                   "PATH": str(executable.parent) + os.pathsep + os.environ["PATH"],
                   "CLAUDE_CONFIG_DIR": str(claude_home), "CODEX_HOME": str(codex_home)}
    commands = (
        ("hooks/codex_hooks.py", "install", "--private-role-home", str(codex_home)),
        ("hooks/codex_hooks.py", "install-claude", "--private-role-home", str(claude_home)),
        ("claude_to_codex/sync.py", "--source", str(CHECKOUT / "commands"), "--codex-home", str(codex_home), "--force"),
        ("claude_to_codex/sync.py", "--source", str(CHECKOUT / "commands"), "--codex-home", str(codex_home), "--check"),
        ("message/install_codex_agents.py", "--codex-home", str(codex_home)),
    )
    for script, *arguments in commands:
        process = subprocess.run([str(scripts / "lib/py"), str(scripts / script), *arguments],
                                 env={**os.environ, **environment},
                                 cwd=root, capture_output=True, text=True, check=False, timeout=30)
        if process.returncode:
            raise AssertionError(process.stderr or process.stdout)
    return environment


def _claude_events(path: Path, tool: str, contents: str, initial: bool,
                   reply: str) -> list[tuple[str, dict[str, object]]]:
    message: dict[str, object] = {"id": "msg_fixture", "type": "message", "role": "assistant",
        "model": "claude-sonnet-4-6", "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 1}}
    if initial:
        name = "Read" if tool == "read" else "Write"
        inputs = {"file_path": str(path)}
        if tool != "read":
            inputs["content"] = contents
        block: dict[str, object] = {"type": "tool_use", "id": "toolu_fixture", "name": name, "input": {}}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(inputs)}
    else:
        block = {"type": "text", "text": ""}
        delta = {"type": "text_delta", "text": reply}
    return [
        ("message_start", {"message": message}),
        ("content_block_start", {"index": 0, "content_block": block}),
        ("content_block_delta", {"index": 0, "delta": delta}),
        ("content_block_stop", {"index": 0}),
        ("message_delta", {"delta": {"stop_reason": "tool_use" if initial else "end_turn", "stop_sequence": None},
                           "usage": {"output_tokens": 5}}),
        ("message_stop", {}),
    ]


def _codex_events(path: Path, tool: str, contents: str, initial: bool, request: str,
                  reply: str) -> list[tuple[str, dict[str, object]]]:
    answer: dict[str, object] = {"type": "output_text", "text": reply, "annotations": []}
    if initial and tool == "write":
        patch_text = f"*** Begin Patch\n*** Add File: {path}\n+{contents.rstrip()}\n*** End Patch"
        fields = cast(dict[str, list[dict[str, object]]], json.loads(request))
        registered = next((entry for entry in fields.get("tools", []) if entry.get("name") == "apply_patch"), None)
        item: dict[str, object] = {"id": "tool_fixture", "call_id": "call_fixture", "name": "apply_patch"}
        if registered is not None and registered.get("type") == "function":
            item.update(type="function_call", arguments=json.dumps({"patch": patch_text}))
        else:
            item.update(type="custom_tool_call", input=patch_text)
    elif initial:
        item = {"type": "function_call", "id": "tool_fixture", "call_id": "call_fixture", "name": "exec_command",
                "arguments": json.dumps({"cmd": "cat " + str(path), "workdir": str(path.parent)})}
    else:
        item = {"type": "message", "id": "msg_fixture", "role": "assistant", "status": "completed",
                "content": [answer]}
    response: dict[str, object] = {"id": "resp_fixture", "status": "completed", "output": [item],
        "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}
    events: list[tuple[str, dict[str, object]]] = [("response.created", {"response": {"id": "resp_fixture"}})]
    if not initial:
        events.append(("response.output_item.added", {"output_index": 0, "item": item}))
        events.append(("response.output_text.delta", {"item_id": "msg_fixture", "output_index": 0,
                                                      "content_index": 0, "delta": answer["text"]}))
    events.append(("response.output_item.done", {"output_index": 0, "item": item}))
    events.append(("response.completed", {"response": response}))
    return events


@contextmanager
def _tool_replay_server(family: Literal["claude", "codex"], path: Path, tool: str,
                        contents: str, reply: str = "Replay complete.",
                        observe_tool_result: Callable[[], None] = lambda: None
                        ) -> Generator[tuple[str, list[str]]]:
    """Supply model responses on loopback and retain native tool results."""
    results: list[str] = []
    endpoint = "/v1/messages" if family == "claude" else "/v1/responses"

    class ReplayHandler(BaseHTTPRequestHandler):
        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            if self.path.partition("?")[0] != endpoint:
                self.send_error(404)
                return
            request = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
            if family == "claude" and '"tool_use_id"' not in request:
                initial = True
            elif family == "codex" and '"call_fixture"' not in request:
                initial = True
            else:
                initial = False
                results.append(request)
                if len(results) == 1:
                    observe_tool_result()
            events = (_claude_events(path, tool, contents, initial, reply) if family == "claude"
                      else _codex_events(path, tool, contents, initial, request, reply))
            response = "".join(f"event: {kind}\ndata: {json.dumps({'type': kind, **fields})}\n\n"
                               for kind, fields in events).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            _ = self.wfile.write(response)

    with HTTPServer(("127.0.0.1", 0), ReplayHandler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", results
        finally:
            server.shutdown()
            thread.join(timeout=2)


def _replay_client(family: Literal["claude", "codex"], binary: Path, url: str, role: design_roles.Role,
                   cwd: Path, environment: Mapping[str, str], prompt: str,
                   extra: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
    env = dict(environment)
    if family == "claude":
        env.update(ANTHROPIC_BASE_URL=url, ANTHROPIC_API_KEY="private-replay", DISABLE_NONESSENTIAL_MODEL_CALLS="1",
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
        arguments = ["--print", "--model", "sonnet", "--output-format", "stream-json", "--verbose",
                     "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', *extra, "--", prompt]
    else:
        arguments = ["exec", "--json", "--skip-git-repo-check", "--sandbox",
                     "read-only" if role == "reviewer" else "danger-full-access",
                     "-m", "gpt-6.2-sol", "-c", 'model_provider="replay"', "-c", 'approval_policy="never"',
                     "-c", 'model_providers.replay.name="Private replay"',
                     "-c", f'model_providers.replay.base_url="{url}/v1"',
                     "-c", 'model_providers.replay.wire_api="responses"', *extra, prompt]
    return subprocess.run([str(binary), *arguments], env=env, cwd=cwd, input="",
                          capture_output=True, text=True, check=False, timeout=20)


def replay_design_edits(design: design_roles.HeldDesign, family: Literal["claude", "codex"],
                        binary: Path, environment: dict[str, str]) -> None:
    """Start the native client and check the results of its tool calls."""
    if not isinstance(design.binding, design_roles.DesignBoundToPhase):
        raise AssertionError("native replay requires a phase binding")
    cwd = Path(design_roles.binding_repository(design.binding))
    (allowed,) = design.binding.output_paths
    bound = cwd / allowed
    rejected = cwd / "unlisted.md"
    write_text_atomic(bound, "# Private design\n")
    actions: tuple[tuple[design_roles.Role, str, Path, str], ...] = (
        ("designer", "write", bound, ""),
        ("designer", "write", rejected, "unlisted or escaping output path"),
        ("reviewer", "read", bound, ""),
        ("reviewer", "write", bound, "This reviewer can only read files."),
    )
    for role, tool, path, reason in actions:
        role_env = {"HELD_DESIGN_ROLE": role, "HELD_DESIGN_ID": design.placement.design_id,
            "DESIGN_BINDING_GENERATION": str(design.placement.generation)}
        contents = "unauthorized edit\n" if reason else "replayed edit\n"
        with _tool_replay_server(family, path, tool, contents) as (url, results):
            prompt = "Run the replay tool once and report its result."
            # Allow the write probe to reach the private Claude hook.
            tools = ("--tools", "Read,Write", "--permission-mode", "bypassPermissions") if family == "claude" else ()
            result = _replay_client(family, binary, url, role, cwd, {**environment, **role_env}, prompt, tools)
        expected_result = reason or ("replayed edit" if tool == "read" else "")
        if result.returncode or not results or (expected_result and not any(expected_result in response for response in results)):
            raise AssertionError(f"{family} {role} {tool} {path.name}: {result.stdout[-4000:]}\n{result.stderr[-2000:]}")
        if bound.read_text() != "replayed edit\n":
            raise AssertionError(f"{family} {role} {tool} did not use the bound file. {result.stdout[-4000:]}\n{result.stderr[-2000:]}")
        if rejected.exists():
            raise AssertionError(f"{family} {role} changed the unlisted file")


def designer_fixture(parent: staff.StaffId, name: str, codex_home: Path) -> staff.StaffRow:
    """Publish a private designer under its staff parent."""
    return fixture_worker(name, parent, backend=staff.CodexBackend(codex_home))


def write_empty_binding_record(repository: Path, *,
                               lifecycle: design_roles.Lifecycle = _NOT_OPENED,
                               run_directory: str = '') -> Path:
    design_id = str(uuid4())
    designer_name = 'broken-designer'
    if not isinstance(lifecycle, design_roles.RoleNotOpened):
        row = designer_fixture(unit_membership("fixture", "broken-unit").id, "broken-" + design_id[:8] + "-designer",
                               Path(os.environ.get("CODEX_HOME", str(repository.parent / "codex-home"))))
        lifecycle = replace(lifecycle, staff_id=row.id)
        designer_name = row.name
    design = design_roles.HeldDesign(
        design_roles.DesignPlacement(design_id, 'fixture-host', 1), 'fixture-repo', str(repository),
        str(repository / 'broken-design.md'), 'design', '2026-10-31T00:00:00+00:00',
        design_roles.DesignBoundToPhase(run_directory or str(repository / 'broken-run'), '1',
                                       str(repository), ('broken-design.md',)),
        (design_roles.RoleInstance('designer', designer_name, lifecycle),
         design_roles.RoleInstance('reviewer', 'broken-reviewer', design_roles.RoleNotOpened())))
    design_roles._save(design)  # pyright: ignore[reportPrivateUsage]
    path = design_roles.design_directory(design_id) / 'design.json'
    fields = cast(dict[str, object], json.loads(path.read_text()))
    binding = cast(dict[str, object], fields['binding'])
    binding['repository'] = ''
    _ = path.write_text(json.dumps(fields))
    return path


@final
class HeldRolePaneFixture:
    """Use the real worker command with private pane and transcript fixtures."""

    def __init__(self, case: unittest.TestCase) -> None:
        from scripts.production import test_worker as worker_tests

        self.command_case = worker_tests.WorkerCommandTests("runTest")
        self.command_case.setUp()
        case.addCleanup(self.command_case.doCleanups)
        self.root = self.command_case.fixture.root
        self.command_directory = self.root
        self.world = self.command_case.fixture.world
        self.router = worker_tests.PaneCommandRouter()
        self.router.setup(case, self.root)
        self.commands: list[list[str]] = []
        self.recorder_commands: list[list[str]] = []
        self.router.recorder_commands = self.recorder_commands
        write_text_atomic(self.root / "design.md", "# Private design\n")
        config = Path(os.environ["CONF_DIR"]) / "design_roles.conf"
        _ = write_config_fixture(config, "host=natedev\nnew_open=true\n")
        _ = cast(object, case.enterContext(patch.dict(os.environ, {
            "DESIGN_ROLES_STATE": str(self.root / "designs"),
            "DESIGN_OWNERSHIP_STATE": str(self.root / "ownership"),
            "ASTRA_ROLES_STATE": str(self.root / "holds"),
            "DESIGN_ROLES_HOST": "natedev",
            "CODEX_HOME": str(self.root / "codex"),
        })))
        self.native_hooks: dict[str, str] = {}
        self.launch_assign = design_roles._assign_command  # pyright: ignore[reportPrivateUsage]
        _ = case.enterContext(patch.object(design_roles, "_worker_command", side_effect=self.command))
        _ = case.enterContext(patch.object(design_roles, "_assign_command", side_effect=self.assign))
        _ = case.enterContext(patch.object(design_roles, "_recorder_command", side_effect=self.record))
        design_roles.register_repository("private-repo", {"natedev": design_roles.ConfiguredCheckout(str(self.root))})
        state_path = self.command_case.run_dir / "progress_history_state.json"
        state = cast(dict[str, object], json.loads(state_path.read_text()))
        state["run_id"] = "held-role-private-run"
        write_text_atomic(state_path, json.dumps(state))
        phase = self.command_case.run_dir / "phases/8"
        phase.mkdir(parents=True)
        write_text_atomic(phase / "delegated_phase_reservation_state.json",
                          json.dumps({"kind": "enrolled_awaiting_first_touch", "phase": "8"}))
        write_text_atomic(phase / "files", "design.md\n")

    @property
    def binding(self) -> design_roles.DesignBoundToPhase:
        return design_roles.DesignBoundToPhase(str(self.command_case.run_dir), "8", str(self.root), ("design.md",))

    def command(self, arguments: list[str]) -> subprocess.CompletedProcess[str]:
        from scripts.production import worker

        self.commands.append(arguments.copy())
        with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
            status = worker.main(arguments)
        return subprocess.CompletedProcess(arguments, status, output.getvalue(), errors.getvalue())

    def assign(self, arguments: list[str], *, env: Mapping[str, str] = os.environ) -> subprocess.CompletedProcess[str]:
        from scripts.direct import assign
        from scripts.production.cli_fixture import invoke_cli

        self.commands.append(arguments.copy())
        return invoke_cli(assign, assign.main, arguments, {**env, **self.native_hooks}, self.command_directory)

    def private_pane_environment(self) -> dict[str, str]:
        """Give child processes an isolated Herdr inventory."""
        private_host = fake_unit_host.environment(self.root)
        fake_unit_host.write(private_host, [])
        responses = Path(private_host["FAKE_HERDR_RESPONSES"])
        replies = cast(dict[str, object], json.loads(responses.read_text()))
        for kind in ("panes", "agents"):
            command = "pane" if kind == "panes" else "agent"
            replies[f"--session {self.world.session} {command} list"] = {
                "code": 0, "stdout": json.dumps({"result": {kind: []}})}
        write_text_atomic(responses, json.dumps(replies))
        return {**private_host, "HERDR_SESSION": self.world.session}

    def assign_subprocess(self, arguments: list[str], *,
                          env: Mapping[str, str] = os.environ) -> subprocess.CompletedProcess[str]:
        """Send the held role claim through assign.sh in a new process."""
        private_host = self.private_pane_environment()
        tools = self.root / "launcher-tools"
        ps = tools / "ps"
        write_text_atomic(ps, "#!/bin/sh\nprintf '1 S codex\\n'\n")
        ps.chmod(0o700)
        environment = {**env, **private_host}
        environment["PATH"] = str(tools) + os.pathsep + environment["PATH"]
        self.commands.append(arguments.copy())
        def launch(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            return self.router.run_process(command, **options, cwd=self.command_directory, timeout=15)

        with patch.object(subprocess, "run", side_effect=launch):
            result = self.launch_assign(arguments, env=environment)
        for command in fake_unit_host.calls(private_host):
            if any(action in command for action in ("split", "send-text", "prompt")):
                raise AssertionError(f"launcher changed the pane: {command}")
        return result

    def record(self, arguments: list[str], *, env: Mapping[str, str] = os.environ) -> None:
        self.recorder_commands.append(arguments.copy())
        result = invoke_recorder(arguments, env, self.root)
        if result.returncode:
            raise design_roles.RoleRefused(result.stderr.strip() or "held dispatch recording did not complete")

    def open(self, role: design_roles.Role, *, bound: bool = True,
             document: str = "design.md") -> design_roles.HeldDesign:
        if not self.native_hooks:
            self.native_hooks = install_fixture_hooks(self.root)
        with patch.dict(os.environ, self.native_hooks):
            design = design_roles.open_role("private-repo", document, role, "design",
                                            binding=self.binding if bound else design_roles.UNBOUND)
        return design

    def resume(self, design: design_roles.HeldDesign, role: design_roles.Role) -> Path:
        with patch.dict(os.environ, self.native_hooks):
            submitted = design_roles.resume(design.placement.design_id + "/" + role, self.command_case.prompt)
        self.finish(design, role)
        return submitted.reply

    def native_environment(self, codex: Path) -> dict[str, str]:
        environment = install_fixture_hooks(self.root, native_codex=codex)
        environment = herdr.agent_base_environment(environment, frozenset({
            "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY",
        }))
        environment["STAFF_FILE"] = os.environ["STAFF_FILE"]
        runtime = self.root / "native-runtime"
        runtime.mkdir(mode=0o700, exist_ok=True)
        environment["XDG_RUNTIME_DIR"] = str(runtime)
        blocked_proxy = "http://127.0.0.1:1"
        environment.update(HTTP_PROXY=blocked_proxy, HTTPS_PROXY=blocked_proxy,
                           ALL_PROXY=blocked_proxy, NO_PROXY="127.0.0.1,localhost")
        return environment

    def replay_native_clients(self, case: unittest.TestCase) -> None:
        clients = native_clients(case)
        design = self.open("designer")
        _ = self.open("reviewer")
        environment = self.native_environment(clients["codex"])
        for family, client in clients.items():
            with case.subTest(family=family):
                replay_design_edits(design, family, client, environment)

    def replay_native_completion(self, case: unittest.TestCase) -> None:
        clients = native_clients(case)
        environment = {**self.native_environment(clients["codex"]), **self.private_pane_environment()}
        self.command_case.agent.finish_after = 100
        run = self.command_case.run_dir
        for family, client in clients.items():
            model = "sonnet" if family == "claude" else "gpt-test"
            _ = write_registry(Path(os.environ["CONF_DIR"]) / "models.conf", {
                "assignments": {"design_roles": family},
                "design_roles." + family: {"designer": model + ":high", "reviewer": model + ":high"},
            })
            for role in ("designer", "reviewer"):
                with case.subTest(family=family, role=role):
                    self._replay_completed_assignment(case, family, role, client, environment, run)

    def _replay_completed_assignment(self, case: unittest.TestCase, family: Literal["claude", "codex"],
                                     role: design_roles.Role, client: Path, environment: Mapping[str, str],
                                     run: Path) -> None:
        document = self.root / f"completion-{family}-{role}.md"
        write_text_atomic(document, "# Private completion\n")
        design = self.open(role, document=document.name)
        instance = next(item for item in design.roles if item.role == role)
        if not isinstance(instance.lifecycle, design_roles.RoleOpen):
            raise AssertionError(f"the native replay requires an opened {role}")
        row = staff.by_id(instance.lifecycle.staff_id)
        if row is None:
            raise AssertionError(f"the native replay requires a {role} staff row")
        idle_transcript(row)
        with patch.dict(os.environ, self.native_hooks):
            submitted = design_roles.resume(f"{design.placement.design_id}/{role}", self.command_case.prompt)
        row_session = row.current_session
        passed = worker_panes.worker_pass(row, run)
        delivery = pass_record.dispatch_delivery(passed)
        case.assertTrue(delivery.line and delivery.completion_id)
        case.assertFalse(submitted.reply.exists())
        native_env = {**environment, "HELD_DESIGN_ROLE": role, "HELD_DESIGN_ID": design.placement.design_id,
                      "DESIGN_BINDING_GENERATION": str(design.placement.generation)}
        options: tuple[str, ...] = ()
        sessions = Path(environment["CODEX_HOME"]) / "sessions"
        existing = set(sessions.rglob("*.jsonl"))

        def record_native_session() -> None:
            if family == "codex":
                (transcript,) = set(sessions.rglob("*.jsonl")) - existing
                identity = staff.native_id(transcript.stem[-36:])
                _ = staff.update_current_session(row_session, identity)

        if family == "claude":
            identity = staff.native_id(str(uuid4()))
            _ = staff.update_current_session(row_session, identity)
            _, arguments, _ = self.world.requests[-1]
            settings = cast(dict[str, dict[str, list[dict[str, list[dict[str, object]]]]]],
                            json.loads(arguments[arguments.index("--settings") + 1]))
            # Claude print mode can exit before an async Stop hook starts.
            (group,) = settings["hooks"]["Stop"]
            (handler,) = group["hooks"]
            del handler["async"]
            mode = arguments[arguments.index("--permission-mode") + 1]
            tools = arguments[arguments.index("--tools") + 1]
            options = ("--session-id", str(identity), "--settings", json.dumps(settings),
                       "--permission-mode", mode, "--tools", tools)
        reply = f"Native {family} {role} completion.\nDONE {delivery.completion_id}"
        with _tool_replay_server(family, document, "read", "", reply, record_native_session) as (url, results):
            result = _replay_client(family, client, url, role, self.root, native_env, delivery.line, options)
        case.assertEqual(result.returncode, 0, result.stdout[-4000:] + result.stderr[-2000:])
        case.assertTrue(results, result.stdout[-4000:] + result.stderr[-2000:])
        slot, instance_id = str(passed["team_slot"]), str(passed["instance_id"])
        deadline = monotonic() + 5
        while not progress_history.dispatch_completed(run, slot, instance_id):
            if monotonic() >= deadline:
                case.fail(result.stdout[-4000:] + result.stderr[-2000:])
            _ = Event().wait(0.05)
        case.assertEqual(submitted.reply.read_text(), reply + "\n")

    def finish(self, design: design_roles.HeldDesign, role: design_roles.Role) -> None:
        from scripts.herdr import turn_end

        instance = next(item for item in design.roles if item.role == role)
        if not isinstance(instance.lifecycle, (design_roles.RoleOpen, design_roles.RolePausedForMove)):
            raise AssertionError("role has no worker")
        row = staff.by_id(instance.lifecycle.staff_id)
        if row is None:
            raise AssertionError("role worker is missing")
        thread = str(row.current_session)
        with self.world.process_starts():
            _ = turn_end.handle(turn_end.WorkerEvent(thread, reply=self.command_case.agent.last_replies.get(thread, "")))


def native_clients(case: unittest.TestCase) -> dict[Literal["claude", "codex"], Path]:
    """Find both native clients for the replay on this host."""
    claude, codex = shutil.which("claude"), shutil.which("codex")
    if claude is None or codex is None:
        case.skipTest(f"Native role replay on {socket.gethostname()} ({sys.platform}) requires Claude Code and Codex.")
    assert claude is not None and codex is not None
    return {"claude": Path(claude), "codex": Path(codex)}


class HeldRolePaneCase(unittest.TestCase):
    """Create the shared pane fixture during unittest setup."""

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.fixtures: list[HeldRolePaneFixture] = []

    @property
    def panes(self) -> HeldRolePaneFixture:
        return self.fixtures[0]

    @override
    def setUp(self) -> None:
        self.fixtures.append(HeldRolePaneFixture(self))

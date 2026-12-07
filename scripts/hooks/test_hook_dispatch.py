"""Compare dispatch with separate hooks and exercise hook isolation and merging."""

from __future__ import annotations

import io
import json
import math
import os
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from unittest import mock
from scripts.hooks import hook_dispatch
from scripts.lib.in_process_test_support import call_main
from scripts.lint.memory_test_support import write_config_fixture
from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.production import staff
from scripts.production.staff_test_support import fixture_runtime_id
from typing import NamedTuple, cast, override
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.testing_folders import run_environment
from scripts.hooks.test_showrunner_guard import AGENT_REASON, DRIVER as GUARD_DRIVER, GuardFixture


from scripts.copies.test_copy_guard import argv_policy_cases, repair_policy_cases, shell_policy_cases, unresolved_policy_cases

HOOKS = Path(__file__).resolve().parent
DISPATCH = HOOKS / "hook_dispatch.py"
# One bytecode folder serves every hook start in this module. A fresh copy has no
# bytecode, so without it each start compiles every imported module again.
BYTECODE = tempfile.TemporaryDirectory(prefix="hook-dispatch-bytecode-")
ROOT = HOOKS.parents[1]
# The synchronous hooks: order, matcher, timeout.
LEGACY: dict[str, tuple[tuple[str, str, float], ...]] = {
    "pre_tool_use": (
        ("pre-tool-use-heredoc-guard.py", "Bash", 600),
        ("pre-tool-use-tool-output-read.py", "Bash", 600),
        ("pre-tool-use-procfd-guard.py", "Bash", 5),
        ("pre-tool-use-showrunner-move-guard.py", "Bash", 600),
        ("pre-tool-use-change-review-gate.py", "Bash", 600),
        ("pre-tool-use-checkpoint-doc-gate.py", "Bash", 600),
        ("pre-tool-use-git-guard.py", "Bash", 10),
        ("pre-tool-use-scratch-guard.py", "Bash|Write|NotebookEdit", 10),
    ),
    "post_tool_use": (
        ("post-tool-use-basedpyright.py", "Edit|MultiEdit|Write", 600),
        ("post-tool-use-fn-length.py", "Edit|MultiEdit|Write", 600),
        ("post-tool-use-context-usage.py", "", 600),
    ),
    "stop": (
        ("compaction-marker-clear.py", "", 10),
        ("stop-conversation-pause.py", "", 600),
        ("stop-context-deferral.py", "", 10),
        ("herdr_tab_title.py", "", 600),
    ),
}
RETIRED_HOOKS = (
    "post-tool-use-banned-words.py",
    "post-tool-use-banned-words-block.py",
    "stop-assistant-prose-banned-words.py",
)


def object_fields(value: object) -> dict[str, object]:
    assert isinstance(value, dict), value
    return cast(dict[str, object], value)


def parsed_output(stdout: str) -> dict[str, object]:
    return object_fields(cast(object, json.loads(stdout))) if stdout.strip() else {}


class HookOutcome(NamedTuple):
    filename: str
    code: int
    stdout: str
    stderr: str


class EventOutcome(NamedTuple):
    code: int
    output: dict[str, object]
    stderr: str


def old_hook_combination(outcomes: Sequence[HookOutcome]) -> EventOutcome:
    """Independent oracle for the effect of separately registered hooks."""
    refused = [result.stderr.rstrip("\n") for result in outcomes if result.code == 2]
    if refused:
        return EventOutcome(2, {}, "\n\n".join(refused))
    documents: list[dict[str, object]] = []
    for result in outcomes:
        try:
            document = parsed_output(result.stdout) if result.code == 0 else {}
        except (ValueError, AssertionError):
            document = {}
            invalid = True
        else:
            invalid = False
        if result.code != 0 or invalid:
            detail = result.stderr.strip() or f"exit {result.code}"
            document = cast(dict[str, object], {"systemMessage": f"{result.filename} hook error: {detail}"})
        if document:
            documents.append(document)
    merged: dict[str, object] = {}
    specifics = [object_fields(doc["hookSpecificOutput"]) for doc in documents if "hookSpecificOutput" in doc]
    for source, target in ((documents, merged), (specifics, {})):
        for document in source:
            for key, value in document.items():
                _ = target.setdefault(key, value)
        for key, separator in (("additionalContext", "\n\n"), ("systemMessage", "\n")):
            values = [str(doc[key]) for doc in source if key in doc]
            if values:
                target[key] = separator.join(values)
        if source is specifics and specifics:
            ranks = {"allow": 0, "ask": 1, "defer": 2, "deny": 3}
            decisions = [doc for doc in source if "permissionDecision" in doc]
            if decisions:
                winner = max(decisions, key=lambda doc: ranks[str(doc["permissionDecision"])])["permissionDecision"]
                target["permissionDecision"] = winner
                target["permissionDecisionReason"] = "\n\n".join(
                    str(doc["permissionDecisionReason"]) for doc in decisions
                    if doc["permissionDecision"] == winner and "permissionDecisionReason" in doc
                )
            merged["hookSpecificOutput"] = target
    stopped = [doc for doc in documents if doc.get("continue") is False]
    if stopped:
        merged["continue"] = False
        merged["stopReason"] = "\n".join(str(doc["stopReason"]) for doc in stopped if "stopReason" in doc)
    blocked = [doc for doc in documents if doc.get("decision") == "block"]
    if blocked:
        merged["decision"] = "block"
        merged["reason"] = "\n\n".join(str(doc["reason"]) for doc in blocked if "reason" in doc)
    return EventOutcome(0, merged, "")


class IsolatedHookTests(unittest.TestCase):
    root: Path = Path()
    home: Path = Path()
    environment: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        temp = self.root / "temp"
        temp.mkdir()
        staff_file = self.root / "staff.json"
        _ = staff_file.write_text('{"schema":2,"rows":[]}\n', encoding="utf-8")
        # Start afresh: never inherit a director's active run, state, pane or log paths.
        self.environment = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL") if key in os.environ}
        # Hooks keep the run marker and private session roots of this test run.
        self.environment.update(run_environment())
        self.environment.update({
            **interpreter_cache_environment(self.root / "cache"), "HOME": str(self.home), "TMPDIR": str(temp), "USER_ZONE": "UTC",
            "XDG_STATE_HOME": str(self.home / ".local/state"),
            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
            "CLAUDE_CONTEXT_HOOK_DEBUG": "0", "CLAUDE_CONTEXT_HOOK_MODE": "dynamic",
            "CONVERSATION_PAUSE_STATE_DIR": str(self.root / "pause"),
            "FN_LENGTH_HOOK_STATE": str(self.root / "fn-length"),
            "STAFF_FILE": str(staff_file),
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "PYTHONPYCACHEPREFIX": BYTECODE.name,
        })

    def run_python(self, arguments: list[str], payload: dict[str, object]) -> subprocess.CompletedProcess[str]:
        if "tool_name" in payload:
            payload = {"session_id": "dispatcher-test", **payload}
        return subprocess.run([str(Path(__file__).resolve().parents[2] / "scripts/lib/py"), *arguments], input=json.dumps(payload),
                              text=True, capture_output=True, check=False, timeout=TEST_HANG_GUARD_SECS,
                              env=self.environment, cwd=self.root)

    def call_dispatch(self, event: str, hooks: Sequence[hook_dispatch.HookRegistration],
                      payload: dict[str, object]) -> subprocess.CompletedProcess[str]:
        """Run the dispatcher main in this process with `hooks` as the event table.

        The result is the result of a child start. Hook bytecode goes to the module bytecode folder,
        as in a child start.
        """
        with (mock.patch.dict(hook_dispatch.EVENTS, {event: tuple(hooks)}),
              mock.patch.object(sys, "pycache_prefix", BYTECODE.name)):
            return call_main(hook_dispatch.main, [DISPATCH, event], env=self.environment, cwd=self.root,
                             input=json.dumps(payload))

    def event_outcome(self, result: subprocess.CompletedProcess[str]) -> EventOutcome:
        return EventOutcome(result.returncode, parsed_output(result.stdout), result.stderr)


class RealHookEquivalenceTests(IsolatedHookTests):
    def test_claude_start_and_stop_pass_a_proved_start_outside_herdr(self) -> None:
        from scripts.agents import pane_record
        from scripts.message import session_records

        identity = staff.native_id(fixture_runtime_id("start-hook"))
        row = staff.StaffRow(identity, "unit", "fixture", staff.StaffRoot(), current_session=identity,
                             exited=staff.Exited("2000-01-01T00:00:00+00:00", "operator", "fixture"))
        pid, generation = 200, "1234"
        proof = staff.ProvedSessionStart(row.id, identity, staff.SessionProcessGeneration(pid, generation))

        def dispatch_stop() -> None:
            stop = json.dumps({"session_id": identity, "hook_event_name": "Stop"})
            with (mock.patch.object(sys, "argv", [str(DISPATCH), "stop"]),
                  mock.patch.object(sys, "stdin", io.StringIO(stop)),
                  mock.patch.dict(hook_dispatch.EVENTS, {"stop": ()}),
                  self.assertRaises(SystemExit) as result):
                hook_dispatch.main()
            self.assertEqual(result.exception.code, 0)

        with (mock.patch.dict(os.environ, self.environment, clear=True),
              mock.patch.object(os, "getppid", return_value=pid),
              mock.patch.object(staff, "local_snapshot", return_value=staff.StaffSnapshot((row,))) as read_staff,
              mock.patch.object(staff, "runtime_id", return_value=identity),
              mock.patch.object(pane_record, "process_arguments", return_value=["claude"]) as read_process,
              mock.patch.object(session_records, "process_start", return_value=generation),
              mock.patch.object(staff, "record_start") as record_start):
            start = json.dumps({"session_id": identity, "hook_event_name": "SessionStart"})
            with (mock.patch.object(sys, "stdin", io.StringIO(start)),
                  self.assertRaises(SystemExit) as exit_result):
                _ = runpy.run_path(str(HOOKS / "session-start-pane-record.py"), run_name="__main__")
            self.assertEqual(exit_result.exception.code, 0)
            record_start.assert_called_once_with(proof)
            record_start.reset_mock()
            dispatch_stop()
            record_start.assert_called_once_with(proof)
            read_staff.return_value = staff.StaffSnapshot((replace(row, exited=staff.Active()),))
            read_staff.reset_mock()
            read_process.reset_mock()
            record_start.reset_mock()
            dispatch_stop()
            read_staff.assert_called_once_with()
            read_process.assert_not_called()
            record_start.assert_not_called()

    def test_context_deferral_block_reaches_the_caller(self) -> None:
        config = self.root / "config"
        _ = write_config_fixture(config / "context_deferral.conf", "# whole: 1..\nwindow=200\n")
        patterns = ROOT / "config/context_deferral_patterns.txt"
        _ = shutil.copyfile(patterns, config / patterns.name)
        self.environment["CONF_DIR"] = str(config)
        result = self.run_python([str(DISPATCH), "stop"], {
            "last_assistant_message": "I will do it after the context reset.",
        })
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertEqual(result.stderr, "Compaction runs by itself mid-work; do the work now.\n")

    def compare(self, event: str, payload: dict[str, object]) -> EventOutcome:
        results: list[HookOutcome] = []
        for filename, matcher, _timeout in LEGACY[event]:
            if matcher and payload.get("tool_name") not in matcher.split("|"):
                continue
            result = self.run_python([str(HOOKS / filename)], payload)
            self.assertEqual(result.returncode, 0, f"{filename}: {result.stderr}")
            results.append(HookOutcome(filename, result.returncode, result.stdout, result.stderr))
        expected = old_hook_combination(results)
        actual = self.run_python([str(DISPATCH), event], payload)
        self.assertEqual(self.event_outcome(actual), expected)
        if not expected.output:
            self.assertEqual(actual.stdout, "")
        return expected

    def test_pre_tool_use_matches_separate_hooks(self) -> None:
        cases = (
            ("allows", {"command": "printf ready"}, ""),
            ("heredoc", {"command": "cat <<EOF\n$(date)\nEOF"}, "unquoted heredoc"),
            ("tool-output-read", {
                "command": f"awk 'NR > 2' {self.home}/.claude/projects/project/tool-results/result.txt",
            }, "this awk read of saved tool output"),
            ("procfd", {"command": "cat /proc/123/fd/4"}, "Refused cat on /proc/123/fd/4"),
            ("scratch", {"command": f"mkdir {self.home}/rust/loose"}, "new loose folder"),
            ("checkpoint", {"command": 'git commit -m "checkpoint(test): hooks"'}, "Change-Review"),
            ("git-guard", {"command": "cd /tmp && git push -q origin x"}, "run git push alone"),
        )
        for label, tool_input, reason in cases:
            with self.subTest(case=label):
                expected = self.compare("pre_tool_use", {
                    "tool_name": "Bash", "tool_input": tool_input, "cwd": str(self.root),
                })
                if reason:
                    decision = object_fields(expected.output["hookSpecificOutput"])
                    self.assertEqual(decision["permissionDecision"], "deny")
                    self.assertIn(reason, str(decision["permissionDecisionReason"]))
                else:
                    self.assertEqual(expected.output, {})

    def test_write_runs_only_scratch_guard(self) -> None:
        outcome = self.compare("pre_tool_use", {
            "tool_name": "Write", "cwd": str(self.root),
            "tool_input": {"file_path": str(self.home / "rust/loose/file.txt"), "content": "ready"},
        })
        self.assertEqual(object_fields(outcome.output["hookSpecificOutput"])["permissionDecision"], "deny")

    def test_post_tool_use_matches_separate_hooks(self) -> None:
        for tool, tool_input, tool_response in (
            ("Read", {"file_path": str(self.root / "notes.txt")}, {"content": "zorblax"}),
            ("Bash", {"command": "printf ready"}, {"stdout": "ready"}),
            ("Write", {"file_path": str(self.root / "notes.txt"), "content": "A zorblax claim."}, {}),
        ):
            with self.subTest(tool=tool):
                outcome = self.compare("post_tool_use", {
                    "tool_name": tool, "tool_input": tool_input, "tool_response": tool_response,
                    "cwd": str(self.root),
                })
                self.assertEqual(outcome, EventOutcome(0, {"continue": True} if tool == "Write" else {}, ""))

    def test_dispatcher_allows_stop_during_an_active_run_near_compaction(self) -> None:
        session_id = fixture_runtime_id("dispatcher-active-director")
        run = self.root / "unit-run"
        run.mkdir()
        _ = (run / "director").write_text(session_id + "\n", encoding="utf-8")
        row = staff.StaffRow(staff.StaffId(session_id), "showrunner", "director", staff.StaffRoot(),
                             current_session=staff.StaffId(session_id), run=staff.OpenRun(run))
        _ = Path(self.environment["STAFF_FILE"]).write_text(json.dumps({"schema": 2, "rows": [row.to_json()]}))
        settings = self.home / ".claude/settings.json"
        settings.parent.mkdir(parents=True)
        _ = settings.write_text(json.dumps({"autoCompactWindow": 200_000}), encoding="utf-8")
        transcript = self.root / "active-transcript.jsonl"
        _ = transcript.write_text(json.dumps({
            "type": "assistant", "message": {
                "role": "assistant", "model": "claude-sonnet-4-5",
                "content": [{"type": "text", "text": "The checks passed."}],
                "usage": {"input_tokens": 170_000},
            },
        }) + "\n", encoding="utf-8")

        outcome = self.compare("stop", {
            "session_id": session_id, "transcript_path": str(transcript),
            "last_assistant_message": "The checks passed.",
        })
        self.assertEqual(outcome, EventOutcome(0, {}, ""))

    def test_stop_matches_separate_hooks(self) -> None:
        transcript = self.root / "transcript.jsonl"
        for message in ("The checks passed.", "A zorblax claim."):
            with self.subTest(message=message):
                _ = transcript.write_text(json.dumps({
                    "type": "assistant", "message": {"role": "assistant", "content": [
                        {"type": "text", "text": message},
                    ]},
                }) + "\n", encoding="utf-8")
                outcome = self.compare("stop", {
                    "session_id": "dispatcher-test", "transcript_path": str(transcript),
                    "last_assistant_message": message,
                })
                self.assertEqual(outcome, EventOutcome(0, {}, ""))


class FakeHook(NamedTuple):
    source: str
    timeout: float = 1
    matcher: str = ""


def emit(document: dict[str, object]) -> str:
    return f"import json\nprint(json.dumps({document!r}))\n"


class FakeHookTests(IsolatedHookTests):
    def fake_files(self, hooks: Sequence[FakeHook]) -> list[tuple[str, str, float]]:
        rows: list[tuple[str, str, float]] = []
        for index, hook in enumerate(hooks):
            path = self.root / f"fake-{index}.py"
            script = (
                "def main():\n" + textwrap.indent(hook.source, "    ")
                + "\n\nif __name__ == '__main__':\n    raise SystemExit(main())\n"
            )
            _ = path.write_text(script, encoding="utf-8")
            rows.append((str(path), hook.matcher, hook.timeout))
        return rows

    def run_fakes(self, event: str, hooks: Sequence[FakeHook], tool: str = "Bash") -> EventOutcome:
        specs = [hook_dispatch.HookSpec(filename, matcher or None, timeout)
                 for filename, matcher, timeout in self.fake_files(hooks)]
        result = self.call_dispatch(event, specs, {"tool_name": tool})
        outcome = self.event_outcome(result)
        if outcome.code == 0 and not outcome.output:
            self.assertEqual(result.stdout, "")
        return outcome

    def test_two_exit_two_hooks_join_stderr_in_table_order(self) -> None:
        outcome = self.run_fakes("pre_tool_use", [
            FakeHook("import sys\nprint('first refusal', file=sys.stderr)\nraise SystemExit(2)"),
            FakeHook(emit({"systemMessage": "discarded"})),
            FakeHook("import sys\nprint('second refusal', file=sys.stderr)\nraise SystemExit(2)"),
        ])
        self.assertEqual(outcome, EventOutcome(2, {}, "first refusal\n\nsecond refusal\n"))

    def test_permission_precedence_and_only_winning_reasons(self) -> None:
        for winner, decisions in (
            ("deny", ("ask", "deny", "allow", "defer", "deny")),
            ("defer", ("ask", "defer", "allow", "defer")),
            ("ask", ("allow", "ask", "ask")),
            ("allow", ("allow", "allow")),
        ):
            with self.subTest(winner=winner):
                outcome = self.run_fakes("pre_tool_use", [
                    FakeHook(emit({"hookSpecificOutput": {
                        "hookEventName": "PreToolUse", "permissionDecision": decision,
                        "permissionDecisionReason": f"reason {index}",
                    }})) for index, decision in enumerate(decisions)
                ])
                self.assertEqual(outcome.code, 0)
                self.assertEqual(outcome.stderr, "")
                specific = object_fields(outcome.output["hookSpecificOutput"])
                self.assertEqual(specific["permissionDecision"], winner)
                self.assertEqual(specific["permissionDecisionReason"], "\n\n".join(
                    f"reason {index}" for index, decision in enumerate(decisions) if decision == winner
                ))

    def test_context_messages_and_other_keys_keep_order(self) -> None:
        outcome = self.run_fakes("post_tool_use", [
            FakeHook(emit({"systemMessage": "first", "custom": "kept", "hookSpecificOutput": {
                "hookEventName": "PostToolUse", "additionalContext": "context one", "custom": 1,
            }})),
            FakeHook(emit({"systemMessage": "second", "custom": "lost", "hookSpecificOutput": {
                "hookEventName": "PostToolUse", "additionalContext": "context two", "custom": 2,
            }})),
        ])
        self.assertEqual(outcome, EventOutcome(0, {
            "systemMessage": "first\nsecond", "custom": "kept", "hookSpecificOutput": {
                "hookEventName": "PostToolUse", "additionalContext": "context one\n\ncontext two", "custom": 1,
            },
        }, ""))

    def test_stop_blocks_join_only_blocking_reasons(self) -> None:
        outcome = self.run_fakes("stop", [
            FakeHook(emit({"decision": "approve", "reason": "ignored"})),
            FakeHook(emit({"decision": "block", "reason": "first"})),
            FakeHook(emit({"decision": "block", "reason": "second"})),
        ])
        self.assertEqual(outcome, EventOutcome(0, {"decision": "block", "reason": "first\n\nsecond"}, ""))

    def test_continue_false_wins_and_joins_its_reasons(self) -> None:
        outcome = self.run_fakes("stop", [
            FakeHook(emit({"continue": True, "stopReason": "ignored"})),
            FakeHook(emit({"continue": False, "stopReason": "first"})),
            FakeHook(emit({"continue": False, "stopReason": "second"})),
        ])
        self.assertEqual(outcome, EventOutcome(0, {"continue": False, "stopReason": "first\nsecond"}, ""))

    def test_crash_exit_three_and_invalid_json_do_not_stop_later_hooks(self) -> None:
        for source, detail in (
            ("raise RuntimeError('fixture fault')", "RuntimeError: fixture fault"),
            ("raise SystemExit(3)", "exit 3"),
            ("print('not JSON')", "exit 0"),
            ("import sys\nprint('first line\\nsecond line', file=sys.stderr)\nraise SystemExit(3)",
             "first line\nsecond line"),
        ):
            with self.subTest(source=source):
                outcome = self.run_fakes("post_tool_use", [
                    FakeHook(source), FakeHook(emit({"systemMessage": "later hook ran"})),
                ])
                if detail == "RuntimeError: fixture fault":
                    self.assertEqual((outcome.code, outcome.stderr), (0, ""))
                    self.assertEqual(set(outcome.output), {"systemMessage"})
                    message = str(outcome.output["systemMessage"])
                    self.assertTrue(message.startswith("fake-0.py hook error: Traceback (most recent call last):\n"))
                    self.assertTrue(message.endswith(f"{detail}\nlater hook ran"))
                else:
                    self.assertEqual(outcome, EventOutcome(0, {
                        "systemMessage": f"fake-0.py hook error: {detail}\nlater hook ran",
                    }, "not JSON\n" if detail == "exit 0" else ""))

    def test_timeout_discards_partial_output_and_runs_later_hook(self) -> None:
        later: dict[str, object] = {"custom": "later", "systemMessage": "later hook ran"}
        for stalled in ("hook", "preload"):
            with self.subTest(stalled=stalled):
                if stalled == "hook":
                    outcome = self.run_fakes("post_tool_use", [
                        FakeHook("import time\nprint('{\"custom\": \"discarded\"}', flush=True)\ntime.sleep(0.5)", 0.04),
                        FakeHook(emit(later)),
                    ])
                else:
                    entered = self.root / "preload-entered"
                    finished = self.root / "preload-finished"
                    for name, source in (("stop-context-deferral.py", "pass"), ("herdr_tab_title.py", emit(later))):
                        _ = (self.root / name).write_text(source)
                    driver = (
                        "import sys, time\nfrom pathlib import Path\n"
                        + "from scripts.hooks import hook_dispatch as dispatch\n"
                        + "def preload(modules):\n"
                        + f"    Path({str(entered)!r}).touch()\n"
                        + "    time.sleep(1.5)\n"
                        + f"    Path({str(finished)!r}).touch()\n"
                        + "dispatch.HOOK_SETUP_SECONDS = 0.5\ndispatch._preload_shared_dependencies = preload\n"
                        + f"dispatch.HOOKS = Path({str(self.root)!r})\n"
                        + "dispatch.EVENTS['stop'] = tuple(dispatch.HookSpec(name, None) for name in "
                        + "('stop-context-deferral.py', 'herdr_tab_title.py'))\n"
                        + "sys.argv = ['hook_dispatch.py', 'stop']\ndispatch.main()\n"
                    )
                    outcome = self.event_outcome(self.run_python(["-c", driver], {}))
                    self.assertTrue(entered.exists())
                    self.assertFalse(finished.exists())
                self.assertEqual(outcome, EventOutcome(0, later, ""))

    def test_deadline_kills_and_reaps_a_blocked_hook(self) -> None:
        with self.subTest(cancelled="hook"):
            self.check_blocked_hook_deadline()
        with self.subTest(cancelled="dispatcher"):
            self.check_dispatcher_exit_after_approval()

    def check_blocked_hook_deadline(self) -> None:
        pid_file = self.root / "blocked-pid"
        unwound = self.root / "blocked-finally"
        outcome = self.run_fakes("post_tool_use", [
            FakeHook("import os, sys, time\nfrom pathlib import Path\n"
                     + f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
                     + "print('{\"custom\": \"discarded\"}', flush=True)\n"
                     + "print('discarded stderr', file=sys.stderr, flush=True)\n"
                     + "try:\n    time.sleep(60)\nfinally:\n"
                     + f"    Path({str(unwound)!r}).touch()\n", 0.5),
            FakeHook("import os\nfrom pathlib import Path\n"
                     + f"pid = int(Path({str(pid_file)!r}).read_text())\n"
                     + "try:\n    os.kill(pid, 0)\nexcept ProcessLookupError:\n"
                     + "    print('{\"reaped\": true}')\n"),
        ])
        self.assertEqual(outcome, EventOutcome(0, {"reaped": True}, ""))
        self.assertFalse(unwound.exists())

    def check_dispatcher_exit_after_approval(self) -> None:
        later = self.root / "later-hook-ran"
        _ = (self.root / "stop-context-deferral.py").write_text(
            "import os, socket\n"
            + "with socket.socket(fileno=int(os.environ['DISPATCH_TEST_CONTROL_FD'])) as control:\n"
            + "    control.sendall(b'1')\n"
            + "    assert control.recv(1) == b'1'\n",
        )
        _ = (self.root / "herdr_tab_title.py").write_text(
            "from pathlib import Path\n" + f"Path({str(later)!r}).touch()\n",
        )
        driver = textwrap.dedent(f"""
            import os, signal, socket, sys
            from pathlib import Path
            from scripts.hooks import hook_dispatch as dispatch

            supervisor, hook = socket.socketpair()
            with supervisor, hook:
                pid = os.fork()
                if pid == 0:
                    supervisor.close()
                    os.environ['DISPATCH_TEST_CONTROL_FD'] = str(hook.fileno())
                    dispatch.HOOKS = Path({str(self.root)!r})
                    dispatch.EVENTS['stop'] = tuple(dispatch.HookSpec(name, None, 5) for name in
                                                    ('stop-context-deferral.py', 'herdr_tab_title.py'))
                    sys.argv = ['hook_dispatch.py', 'stop']
                    dispatch.main()
                hook.close()
                supervisor.settimeout(5)
                try:
                    assert supervisor.recv(1) == b'1'
                finally:
                    os.kill(pid, signal.SIGKILL)
                    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == -signal.SIGKILL
                supervisor.sendall(b'1')
                assert supervisor.recv(1) == b''
            """)
        result = self.run_python(["-c", driver], {})
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertFalse(later.exists())

    def test_hook_can_install_and_receive_its_own_alarm(self) -> None:
        outcome = self.run_fakes("stop", [FakeHook(
            "import json, signal\n"
            + "alarms = {signal.SIGALRM}\nsignal.pthread_sigmask(signal.SIG_BLOCK, alarms)\n"
            + "signal.setitimer(signal.ITIMER_REAL, 0.02)\n"
            + "print(json.dumps({'alarm_received': signal.sigwait(alarms) == signal.SIGALRM}))\n"
        )])
        self.assertEqual(outcome, EventOutcome(0, {"alarm_received": True}, ""))

    def test_alarm_handler_stays_in_the_hook_child(self) -> None:
        rows = self.fake_files([
            FakeHook("import signal\n"
                     + "alarms = {signal.SIGALRM}\nsignal.pthread_sigmask(signal.SIG_BLOCK, alarms)\n"
                     + "signal.raise_signal(signal.SIGALRM)\n"
                     + "if signal.sigwait(alarms) == signal.SIGALRM: print('alarm received')\n"),
            FakeHook("import signal\nprint(signal.SIGALRM not in signal.pthread_sigmask(signal.SIG_BLOCK, set()))\n"),
        ])
        driver = (
            "import json, signal\nfrom pathlib import Path\n"
            + "from scripts.hooks.hook_dispatch import run_hook\n"
            + "before = signal.getsignal(signal.SIGALRM)\nmask = signal.pthread_sigmask(signal.SIG_BLOCK, set())\n"
            + "installs = []\n"
            + "def track(signum, handler):\n    installs.append(signum)\n    raise AssertionError('signal handler')\n"
            + "signal.signal = track\n"
            + f"results = [run_hook(Path(path), '{{}}', limit) for path, _, limit in {rows!r}]\n"
            + "print(json.dumps({'outputs': [r.stdout for r in results], 'installs': installs,\n"
            + "                  'parent_unchanged': signal.getsignal(signal.SIGALRM) == before and "
            + "signal.pthread_sigmask(signal.SIG_BLOCK, set()) == mask}))\n"
        )
        result = self.run_python(["-c", driver], {})
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(parsed_output(result.stdout), {
            "outputs": ["alarm received\n", "True\n"], "installs": [], "parent_unchanged": True,
        })

    def test_process_environment_argv_and_directory_are_restored(self) -> None:
        self.environment["DISPATCH_FIXTURE"] = "original"
        source = (
            "import os, sys\nos.environ.clear()\nos.environ['DISPATCH_FIXTURE'] = 'changed'\n"
            + f"os.chdir({str(self.home)!r})\nsys.argv[:] = ['changed', 'extra']\n"
        )
        inspect = (
            "import json, os, sys\nprint(json.dumps({'environment': os.environ['DISPATCH_FIXTURE'], "
            + "'cwd': os.getcwd(), 'argv': sys.argv}))\n"
        )
        outcome = self.run_fakes("stop", [FakeHook(source), FakeHook(inspect)])
        self.assertEqual(outcome, EventOutcome(0, {
            "environment": "original", "cwd": str(self.root), "argv": [str(self.root / "fake-1.py")],
        }, ""))

    def test_subprocess_stdout_is_captured_with_its_hook(self) -> None:
        child = emit({"systemMessage": "from child"})
        outcome = self.run_fakes("stop", [FakeHook(
            f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {child!r}], check=True)\n"
        ), FakeHook(emit({"systemMessage": "later"}))])
        self.assertEqual(outcome, EventOutcome(0, {"systemMessage": "from child\nlater"}, ""))

    def test_matchers_skip_other_tools_and_preserve_table_order(self) -> None:
        outcome = self.run_fakes("pre_tool_use", [
            FakeHook(emit({"systemMessage": "bash only"}), matcher="Bash"),
            FakeHook(emit({"systemMessage": "write"}), matcher="Bash|Write|NotebookEdit"),
            FakeHook(emit({"systemMessage": "all"})),
        ], tool="Write")
        self.assertEqual(outcome, EventOutcome(0, {"systemMessage": "write\nall"}, ""))

    def test_empty_hooks_emit_no_json(self) -> None:
        self.assertEqual(self.run_fakes("stop", [FakeHook("pass")]), EventOutcome(0, {}, ""))


class SettingsRegistrationTests(IsolatedHookTests):
    @override
    def setUp(self) -> None:
        super().setUp()
        config = self.root / "config"
        _ = write_config_fixture(config / "copies.conf", "guard_timeout_seconds=10\n")
        _ = write_config_fixture(config / "showrunner_write_guard.conf",
                                 "policy_timeout_seconds=2\nreport_budget_seconds=0.1\nhook_io_overhead_seconds=5\n")
        self.environment["CONF_DIR"] = str(config)

    def test_matching_hooks_share_parent_imports_and_frozen_objects(self) -> None:
        copy_modules = ["scripts.copies.copies", "scripts.copies.copy_guard", "scripts.lib.conf",
                        "scripts.production.staff"]
        stop_modules = ["scripts.lib.conf", "scripts.lib.script_prompts", "scripts.production.staff"]
        rows: tuple[tuple[str, str, list[str]], ...] = (
            ("pre_tool_use", "Bash", sorted([*copy_modules, "scripts.hooks.checkpoint_gate"])),
            ("pre_tool_use", "Write", copy_modules),
            ("post_tool_use", "Bash", []),
            ("stop", "", stop_modules),
        )
        driver = (
            "import gc, json, sys\nfrom pathlib import Path\n"
            + "from scripts.hooks import hook_dispatch as dispatch\n"
            + f"modules = {sorted({*copy_modules, *stop_modules, 'scripts.hooks.checkpoint_gate'})!r}\n"
            + "record = Path(sys.argv.pop())\ninitial = gc.get_freeze_count()\nenabled = gc.isenabled()\n"
            + "def run_hook(path: Path, payload: str, timeout) -> dispatch.HookResult:\n"
            + "    observation = ([name for name in modules if name in sys.modules], "
            + "gc.get_freeze_count() > 0, gc.isenabled() == enabled)\n"
            + "    with record.open('a') as output: print(json.dumps(observation), file=output)\n"
            + "    return dispatch.HookResult(path.name, 0, '', '')\n"
            + "dispatch.run_hook = run_hook\n"
            + "try: dispatch.main()\nexcept SystemExit as result: assert result.code == 0\n"
            + "restored = gc.get_freeze_count() == initial and gc.isenabled() == enabled\n"
            + "print(json.dumps({'observations': [json.loads(line) for line in record.read_text().splitlines()], "
            + "'restored': restored}))\n"
        )
        for event, tool, modules in rows:
            with self.subTest(event=event, tool=tool):
                record = self.root / f"observations-{event}-{tool}.jsonl"
                result = self.run_python(["-c", driver, event, str(record)], {"tool_name": tool})
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                document = parsed_output(result.stdout)
                observed = cast(list[object], document["observations"])
                self.assertTrue(observed)
                self.assertEqual(observed, [[modules, True, True]] * len(observed))
                self.assertIs(document["restored"], True)

    def test_push_delivery_hook_runs_only_for_push_notifications(self) -> None:
        calls: list[str] = []

        def run_hook(path: Path, _payload: str, _timeout: float | Callable[[], float]) -> hook_dispatch.HookResult:
            calls.append(path.name)
            return hook_dispatch.HookResult(path.name, 0, "", "")

        for tool, expected in (("PushNotification", 1), ("Bash", 0)):
            calls.clear()
            with self.subTest(tool=tool), mock.patch.object(hook_dispatch, "run_hook", run_hook):
                result = self.call_dispatch("post_tool_use", hook_dispatch.POST_TOOL_USE, {"tool_name": tool})
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertIsInstance(calls, list)
                self.assertEqual(calls.count("post-tool-use-push-delivered.py"), expected)

    def test_dispatcher_outer_timeouts_cover_all_hooks_and_overhead(self) -> None:
        driver = (
            "import sys, json, re\n"
            + "from scripts.hooks import hook_dispatch as dispatch\n"
            + "tools = ('Bash', 'Write', 'Edit', 'MultiEdit', 'NotebookEdit', 'Agent', 'PushNotification', '')\n"
            + "print(json.dumps({event: max(sum(spec.timeout + getattr(spec, 'fault_timeout', 0) for spec in table "
            + "if spec.matcher is None or re.fullmatch(spec.matcher, tool)) for tool in tools) "
            + "+ (dispatch.PRE_TOOL_USE_OVERHEAD_SECONDS if event == 'pre_tool_use' "
            + "else dispatch.DISPATCH_OVERHEAD_SECONDS) for event, table in dispatch.EVENTS.items()}))\n"
        )
        result = self.run_python(["-c", driver], {})
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        required_timeouts = parsed_output(result.stdout)
        settings = object_fields(cast(object, json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))))
        registrations = object_fields(settings["hooks"])
        # PostToolUse uses part of the retired hook budget for the write report.
        for event, settings_event, registered_timeout, retired_allowance in (
            ("pre_tool_use", "PreToolUse", 3060, 0),
            ("post_tool_use", "PostToolUse", 2430, 594),
            ("stop", "Stop", 1850, 600),
        ):
            with self.subTest(event=event):
                dispatchers: list[dict[str, object]] = []
                for group_value in cast(list[object], registrations[settings_event]):
                    group = object_fields(group_value)
                    for hook_value in cast(list[object], group["hooks"]):
                        hook = object_fields(hook_value)
                        arguments = shlex.split(str(hook.get("command", "")))
                        if any(Path(argument).name == "hook_dispatch.py" for argument in arguments):
                            dispatchers.append(hook)
                self.assertEqual(len(dispatchers), 1)
                self.assertIn("timeout", dispatchers[0])
                timeout = dispatchers[0]["timeout"]
                self.assertEqual(timeout, registered_timeout)
                self.assertEqual(timeout, math.ceil(cast(float, required_timeouts[event])) + retired_allowance)

    def test_dispatch_tables_equal_legacy_files_matchers_and_timeouts(self) -> None:
        driver = (
            "import sys, json\n"
            + "from scripts.hooks import hook_dispatch as dispatch\n"
            + "tables = {'pre_tool_use': dispatch.PRE_TOOL_USE, 'post_tool_use': dispatch.POST_TOOL_USE, "
            + "'stop': dispatch.STOP}\n"
            + "assert dispatch.EVENTS == tables\n"
            + "print(json.dumps({event: [[spec.filename, spec.matcher or '', spec.timeout] "
            + "for spec in table] for event, table in tables.items()}))\n"
        )
        result = self.run_python(["-c", driver], {})
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        expected = {
            event: [list(row) for row in rows] for event, rows in LEGACY.items()
        }
        expected["pre_tool_use"][-1][0] = "../copies/copy_guard.py"
        matcher = "Bash|Edit|Write|NotebookEdit|MultiEdit|Agent"
        expected["pre_tool_use"].append(["showrunner_guard.py", matcher, 7.1])
        expected["post_tool_use"].append(["post-tool-use-push-delivered.py", "PushNotification", 600])
        expected["post_tool_use"].append(["post-tool-use-sendmessage-miss.py", "SendMessage", 600])
        expected["post_tool_use"].append(["showrunner_guard_writes.py", matcher, 5.1])
        self.assertEqual(parsed_output(result.stdout), expected)

    def test_each_event_registers_dispatch_once_and_removes_old_python_commands(self) -> None:
        settings = object_fields(cast(object, json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))))
        registrations = object_fields(settings["hooks"])
        for event, settings_event, matcher in (
            ("pre_tool_use", "PreToolUse", "Bash|Edit|Write|NotebookEdit|MultiEdit|Agent"),
            ("post_tool_use", "PostToolUse", ""),
            ("stop", "Stop", ""),
        ):
            with self.subTest(event=event):
                groups = cast(list[object], registrations[settings_event])
                dispatchers: list[dict[str, object]] = []
                for group_value in groups:
                    group = object_fields(group_value)
                    for hook_value in cast(list[object], group["hooks"]):
                        hook = object_fields(hook_value)
                        command = str(hook.get("command", ""))
                        for filename, _matcher, _timeout in LEGACY[event]:
                            self.assertNotIn(filename, command)
                        for filename in RETIRED_HOOKS:
                            self.assertNotIn(filename, command)
                        arguments = shlex.split(command)
                        if any(Path(argument).name == "hook_dispatch.py" for argument in arguments):
                            self.assertEqual(Path(arguments[-2]).name, "hook_dispatch.py")
                            self.assertEqual(arguments[-1], event)
                            self.assertEqual(group.get("matcher", ""), matcher)
                            dispatchers.append(hook)
                self.assertEqual(len(dispatchers), 1)

    def test_registered_post_tool_use_and_stop_write_no_retired_state(self) -> None:
        claude = self.home / ".claude"
        claude.mkdir(parents=True)
        (claude / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
        settings_path = claude / "settings.json"
        _ = settings_path.write_bytes((ROOT / "settings.json").read_bytes())
        settings = parsed_output(settings_path.read_text(encoding="utf-8"))
        registrations = object_fields(settings["hooks"])
        for event, payload, expected in (
            ("PostToolUse", {"session_id": "dispatcher-test", "tool_name": "Write", "tool_input": {
                "file_path": str(self.root / "notes.txt"), "content": "A zorblax claim.",
            }}, EventOutcome(0, {"continue": True}, "")),
            ("Stop", {"session_id": "dispatcher-test", "last_assistant_message": "A zorblax claim."},
             EventOutcome(0, {}, "")),
        ):
            with self.subTest(event=event):
                groups = cast(list[object], registrations[event])
                commands = [
                    str(object_fields(hook).get("command", ""))
                    for group in groups
                    for hook in cast(list[object], object_fields(group)["hooks"])
                ]
                (command,) = (command for command in commands if "hook_dispatch.py" in command)
                result = subprocess.run(
                    ["bash", "-c", command], input=json.dumps(payload), env=self.environment,
                    cwd=self.root, capture_output=True, text=True, check=False, timeout=TEST_HANG_GUARD_SECS,
                )
                self.assertEqual(self.event_outcome(result), expected)
                state = claude / "state"
                self.assertFalse(list(state.glob("*forbidden-word*")))

    def test_direct_continuation_has_one_separate_async_rewake_entry(self) -> None:
        settings = object_fields(cast(object, json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))))
        registrations = object_fields(settings["hooks"])
        hooks = [object_fields(hook) for group in cast(list[object], registrations["Stop"])
                 for hook in cast(list[object], object_fields(group)["hooks"])]
        continuation = [hook for hook in hooks if "stop-direct-continue.py" in str(hook.get("command", ""))]
        self.assertEqual(continuation, [{
            "type": "command",
            "command": '\"$HOME/.claude/scripts/lib/py\" \"$HOME/.claude/scripts/hooks/stop-direct-continue.py\"',
            "asyncRewake": True, "rewakeSummary": "Continuing the unit run", "timeout": 60,
        }])


class DispatcherRepairTests(IsolatedHookTests):
    def run_repair_fakes(self, event: str, hooks: Sequence[FakeHook]) -> EventOutcome:
        specs: list[hook_dispatch.HookSpec] = []
        for index, hook in enumerate(hooks):
            path = self.root / f"repair-{index}.py"
            _ = path.write_text(hook.source + "\n", encoding="utf-8")
            specs.append(hook_dispatch.HookSpec(str(path), None, hook.timeout))
        return self.event_outcome(self.call_dispatch(event, specs, {}))

    def test_f001_malformed_common_fields_cannot_erase_valid_block(self) -> None:
        malformed: tuple[dict[str, object], ...] = (
            {"continue": "bad"}, {"continue": 0}, {"suppressOutput": []},
            {"additionalContext": []}, {"systemMessage": False}, {"stopReason": []},
            {"reason": {}}, {"terminalSequence": 1}, {"decision": []},
            {"decision": "invalid"}, {"hookSpecificOutput": []},
            {"hookSpecificOutput": {}},
        )
        for fields in malformed:
            with self.subTest(fields=fields):
                outcome = self.run_repair_fakes("stop", [
                    FakeHook(emit({"systemMessage": "discard this hook", **fields})),
                    FakeHook(emit({"decision": "block", "reason": "valid block"})),
                ])
                self.assertEqual(outcome, EventOutcome(0, {
                    "systemMessage": "repair-0.py hook error: exit 0",
                    "decision": "block", "reason": "valid block",
                }, ""))

    def test_f001_malformed_specific_fields_cannot_erase_valid_deny(self) -> None:
        malformed: tuple[dict[str, object], ...] = (
            {"permissionDecision": []}, {"permissionDecision": None},
            {"permissionDecision": "invalid"}, {"permissionDecisionReason": []},
            {"updatedInput": []}, {"additionalContext": []},
            {"classifierContext": False}, {"hookEventName": "PostToolUse"},
            {"hookEventName": []},
        )
        valid = {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                 "permissionDecisionReason": "valid denial"}
        for fields in malformed:
            with self.subTest(fields=fields):
                outcome = self.run_repair_fakes("pre_tool_use", [
                    FakeHook(emit({"hookSpecificOutput": {**valid, **fields}, "continue": False})),
                    FakeHook(emit({"hookSpecificOutput": valid})),
                ])
                self.assertEqual(outcome, EventOutcome(0, {
                    "systemMessage": "repair-0.py hook error: exit 0",
                    "hookSpecificOutput": valid,
                }, ""))

    def test_f002_closed_streams_retain_output_and_allow_later_hooks(self) -> None:
        for stream in ("stdout", "stderr", "stdin"):
            with self.subTest(stream=stream):
                outcome = self.run_repair_fakes("stop", [
                    FakeHook("import sys\n" + emit({"systemMessage": "before close"})
                             + f"sys.{stream}.close()"),
                    FakeHook(emit({"systemMessage": "later hook ran"})),
                ])
                self.assertEqual(outcome, EventOutcome(0, {
                    "systemMessage": "before close\nlater hook ran",
                }, ""))

    def test_f002_closed_stderr_retains_refusal_and_does_not_stop_cleanup(self) -> None:
        outcome = self.run_repair_fakes("pre_tool_use", [
            FakeHook("import sys\nprint('before close', file=sys.stderr)\n"
                     + "sys.stdout.close()\nsys.stderr.close()\nsys.stdin.close()\nraise SystemExit(2)"),
            FakeHook("import sys\nprint('later refusal', file=sys.stderr)\nraise SystemExit(2)"),
        ])
        self.assertEqual(outcome, EventOutcome(2, {}, "before close\n\nlater refusal\n"))

    def test_f002_closed_stderr_still_captures_crash_and_later_block(self) -> None:
        outcome = self.run_repair_fakes("stop", [
            FakeHook("import sys\nprint('before crash', file=sys.stderr)\n"
                     + "sys.stderr.close()\nraise RuntimeError('closed stderr crash')"),
            FakeHook(emit({"decision": "block", "reason": "later valid block"})),
        ])
        self.assertEqual((outcome.code, outcome.stderr), (0, ""))
        self.assertEqual(outcome.output["decision"], "block")
        self.assertEqual(outcome.output["reason"], "later valid block")
        message = str(outcome.output["systemMessage"])
        self.assertTrue(message.startswith("repair-0.py hook error: before crash\nTraceback"))
        self.assertTrue(message.endswith("RuntimeError: closed stderr crash"))

    def test_f003_non_alarm_signal_handlers_are_restored(self) -> None:
        inspect = (
            "import json, signal\n"
            + "signals = {signal.SIGTERM, signal.SIGUSR1, signal.SIGHUP, signal.SIGPIPE}\n"
            + "def state():\n"
            + "    mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())\n"
            + "    dispositions = {item.name: int(signal.getsignal(item)) for item in signals}\n"
            + "    return [dispositions, sorted(int(item) for item in mask & signals)]\n"
        )
        mutations = (
            ("dispositions", "for item in signals:\n"
             + "    new = signal.SIG_IGN if signal.getsignal(item) == signal.SIG_DFL else signal.SIG_DFL\n"
             + "    signal.signal(item, new)\n"),
            ("mask", "mask = signal.pthread_sigmask(signal.SIG_BLOCK, set())\n"
             + "signal.pthread_sigmask(signal.SIG_SETMASK, mask ^ signals)\n"),
        )
        for changed, mutate in mutations:
            with self.subTest(changed=changed):
                outcome = self.run_repair_fakes("stop", [
                    FakeHook(inspect + "before = state()\n" + mutate
                             + "print(json.dumps({'before': before, 'during': state()}))"),
                    FakeHook(inspect + "print(json.dumps({'after': state()}))"),
                ])
                self.assertEqual((outcome.code, outcome.stderr), (0, ""))
                self.assertNotEqual(outcome.output["before"], outcome.output["during"])
                self.assertEqual(outcome.output["before"], outcome.output["after"])

    def test_f004_error_message_retains_whole_stripped_stderr(self) -> None:
        outcome = self.run_repair_fakes("post_tool_use", [
            FakeHook("import sys\nprint('  first line\\nsecond line  ', file=sys.stderr)\nraise SystemExit(3)"),
            FakeHook(emit({"systemMessage": "later hook ran"})),
        ])
        results: list[HookOutcome] = []
        for index in range(2):
            path = self.root / f"repair-{index}.py"
            separate = self.run_python([str(path)], {})
            results.append(HookOutcome(path.name, separate.returncode, separate.stdout, separate.stderr))
        expected = old_hook_combination(results)
        self.assertEqual(expected, EventOutcome(0, {
            "systemMessage": "repair-0.py hook error: first line\nsecond line\nlater hook ran",
        }, ""))
        self.assertEqual(outcome, expected)

    def test_f004_traceback_includes_exception_and_chained_cause(self) -> None:
        outcome = self.run_repair_fakes("post_tool_use", [
            FakeHook("try:\n    raise ValueError('root cause')\n"
                     + "except ValueError as cause:\n    raise RuntimeError('outer failure') from cause"),
            FakeHook(emit({"systemMessage": "later hook ran"})),
        ])
        self.assertEqual((outcome.code, outcome.stderr), (0, ""))
        message = str(outcome.output["systemMessage"])
        self.assertTrue(message.startswith("repair-0.py hook error: Traceback (most recent call last):"))
        self.assertIn("ValueError: root cause", message)
        self.assertIn("The above exception was the direct cause", message)
        self.assertTrue(message.endswith("RuntimeError: outer failure\nlater hook ran"))


class CopyGuardDispatchTests(IsolatedHookTests):
    def test_copy_policy_child_uses_the_module_loaded_for_its_budget(self) -> None:
        driver = (
            "from scripts.hooks import hook_dispatch as dispatch\n"
            + "from scripts.copies import copy_guard\n"
            + "copy_guard.main = lambda: print('inherited entry point')\n"
            + "hook = dispatch.CopyPolicyHook()\n"
            + "result = dispatch.run_hook(dispatch.HOOKS / hook.filename, '{}', lambda: hook.timeout)\n"
            + "assert result.exit_code == 0 and not result.stderr, result\n"
            + "print(result.stdout, end='')\n"
        )
        result = self.run_python(["-c", driver], {})
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "inherited entry point\n", ""))

    def dispatch_cases(self, commands: Sequence[str | list[str]], cwd: str) -> list[subprocess.CompletedProcess[str]]:
        """Run each real dispatcher entry in one isolated main-thread driver."""
        driver = (
            "import json, os, sys\n"
            + "from io import StringIO\n"
            + "from pathlib import Path\n"
            + "from unittest.mock import patch\n"
            + "from scripts.hooks import hook_dispatch as dispatch\n"
            + "from scripts.production.cli_fixture import invoke_cli\n"
            # Each case forks its hooks from this process. Import their modules once here, not in each child.
            + "from scripts.copies import copies, copy_guard\n"
            + "from scripts.hooks import checkpoint_gate\n"
            + "from scripts.production import change_review, showrunners\n"
            + "payloads = json.load(sys.stdin)['payloads']\nresults = []\n"
            + "for payload in payloads:\n"
            + "    with patch.object(sys, 'stdin', StringIO(json.dumps(payload))):\n"
            + "        result = invoke_cli(dispatch, dispatch.main, ['pre_tool_use'], dict(os.environ), Path.cwd())\n"
            + "    results.append((result.returncode, result.stdout, result.stderr))\n"
            + "print(json.dumps(results))\n"
        )
        payloads = [{"session_id": "dispatcher-test", "tool_name": "Bash",
                     "tool_input": {"command": command}, "cwd": cwd} for command in commands]
        result = self.run_python(["-c", driver], {"payloads": payloads})
        self.assertEqual(result.returncode, 0, result.stderr)
        outcomes = cast(list[tuple[int, str, str]], json.loads(result.stdout))
        return [subprocess.CompletedProcess([str(DISPATCH), "pre_tool_use"], code, stdout, stderr)
                for code, stdout, stderr in outcomes]

    def test_copy_guard_failure_preserves_a_later_hooks_refusal(self) -> None:
        later = self.root / "later-guard.py"
        marker = self.root / "later-ran"
        _ = later.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
                             + "import sys\nprint('later refusal', file=sys.stderr)\nraise SystemExit(2)\n")
        driver = (
            "import sys\n"
            + "from scripts.hooks import hook_dispatch as dispatch\n"
            + "original = dispatch._execute\n"
            + "def execute(path):\n"
            + "    if path.name == 'copy_guard.py':\n"
            + "        raise RuntimeError('guard crashed')\n"
            + "    original(path)\n"
            + "dispatch._execute = execute\n"
            + f"dispatch.EVENTS['pre_tool_use'] = (dispatch.CopyPolicyHook(), dispatch.HookSpec({str(later)!r}, None))\n"
            + "sys.argv = ['hook_dispatch.py', 'pre_tool_use']\ndispatch.main()\n"
        )
        for config in (ROOT / "config", self.root / "missing-config"):
            with self.subTest(config=config.name):
                marker.unlink(missing_ok=True)
                self.environment["CONF_DIR"] = str(config)
                result = self.run_python(["-c", driver], {"tool_name": "Bash", "tool_input": {"command": "true"}})
                self.assertEqual((result.returncode, result.stderr), (2, "later refusal\n"))
                self.assertTrue(marker.exists())

    def test_copy_guard_deadline_is_enforced_by_the_normal_runner(self) -> None:
        completion = self.root / "timed-body-completed"
        later = self.root / "later-hook-ran"
        driver = (
            "import sys, time\n"
            + "from pathlib import Path\n"
            + "from scripts.hooks import hook_dispatch as dispatch\n"
            + "from scripts.copies import copy_guard\n"
            + "copy_guard.hook_timeout = lambda: 0.01\n"
            + "def execute(path):\n"
            + "    if path.name == 'copy_guard.py':\n"
            + "        time.sleep(60)\n"
            + f"        Path({str(completion)!r}).touch()\n"
            + "    else:\n"
            + f"        Path({str(later)!r}).touch()\n"
            + "dispatch._execute = execute\n"
            + "dispatch.EVENTS['pre_tool_use'] = (dispatch.CopyPolicyHook(), dispatch.HookSpec('later.py', None))\n"
            + "sys.argv = ['hook_dispatch.py', 'pre_tool_use']\ndispatch.main()\n"
        )
        result = self.run_python(["-c", driver], {"tool_name": "Bash", "tool_input": {"command": "true"}})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse(completion.exists())
        self.assertTrue(later.exists())

    def test_registered_dispatch_distinguishes_literal_and_executable_substitutions(self) -> None:
        cases = shell_policy_cases()
        results = self.dispatch_cases([case.command for case in cases], "/")
        for case, result in zip(cases, results, strict=True):
            with self.subTest(command=case.command):
                self.assertEqual(result.returncode, 2 if case.operation else 0, result.stderr)
                if case.operation:
                    self.assertTrue(result.stderr.startswith(case.operation + ":"), result.stderr)
                else:
                    self.assertNotIn("copies.py run", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_pre_tool_use_refuses_repository_creation_through_dispatcher(self) -> None:
        result = self.run_python([str(DISPATCH), "pre_tool_use"], {
            "tool_name": "Bash", "tool_input": {"command": "git clone source destination"},
            "cwd": str(self.root),
        })
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("copies.py run", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_interpreter_vectors_and_unresolved_programs_reach_the_dispatcher_policy(self) -> None:
        vectors = argv_policy_cases()
        results = self.dispatch_cases([case[0] for case in vectors], str(self.root))
        for (command, operation), result in zip(vectors, results, strict=True):
            with self.subTest(command=command):
                self.assertEqual(result.returncode, 2 if operation else 0, result.stderr)
                self.assertEqual(result.stderr.split(":", 1)[0] if result.stderr else "", operation)
        unresolved = unresolved_policy_cases()
        results = [self.run_python([str(DISPATCH), "pre_tool_use"], {
            "tool_name": "Bash", "tool_input": {"command": unresolved[0][0]}, "cwd": str(self.root)})]
        results.extend(self.dispatch_cases([case[0] for case in unresolved[1:]], str(self.root)))
        for (command, reason), result in zip(unresolved, results, strict=True):
            with self.subTest(command=command):
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertTrue(result.stderr.startswith("unresolved relevant operation: " + reason + ":"), result.stderr)

    def test_recorded_commands_and_interpreter_descriptor_context_matrix(self) -> None:
        cases = repair_policy_cases()
        results = self.dispatch_cases([case.command for case in cases], str(self.root))
        for case, result in zip(cases, results, strict=True):
            with self.subTest(case=case.name, provenance=case.provenance):
                self.assertEqual(result.returncode, 2 if case.expected else 0, result.stderr)
                if case.expected:
                    self.assertTrue(result.stderr.startswith(case.expected + ":"), result.stderr)
                else:
                    self.assertNotIn("copies.py run", result.stderr)

    def test_service_command_and_other_events_pass_without_guard_refusal(self) -> None:
        for event, command in (
            ("pre_tool_use", "python3 ~/.claude/scripts/copies/copies.py run --repo . --commit HEAD -- true"),
            ("post_tool_use", "git clone source destination"),
        ):
            with self.subTest(event=event):
                result = self.run_python([str(DISPATCH), event], {
                    "tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.root),
                })
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("copies.py run", result.stderr)


    def test_invalid_report_from_another_hook_stays_a_hook_error(self) -> None:
        driver = textwrap.dedent("""
            import os
            from scripts.hooks import hook_dispatch as dispatch

            def report(path, payload, output, timeout, deadline):
                dispatch._write_frame(output, [None, "", ""])
                os._exit(0)

            dispatch._report_hook = report
            dispatch.EVENTS["stop"] = (dispatch.HookSpec("fixture.py", None),)
            dispatch.main()
        """)
        result = self.run_python(["-c", driver, "stop"], {})
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(parsed_output(result.stdout), {"systemMessage": "fixture.py hook error: Invalid hook report."})

    def test_invalid_deadline_reports_an_error_and_runs_the_next_hook(self) -> None:
        driver = textwrap.dedent("""
            import os, sys
            from scripts.hooks import hook_dispatch as dispatch

            invalid = sys.argv.pop().encode()

            def report(path, payload, output, timeout, deadline):
                if path.name == "fixture.py":
                    output.write(invalid + b"\\n")
                    output.flush()
                else:
                    dispatch._write_frame(output, [0, '{"additionalContext":"next hook ran"}', ""])
                os._exit(0)

            dispatch._report_hook = report
            spec = dispatch.HookSpec("fixture.py", None)
            dispatch.EVENTS["stop"] = (
                dispatch.replace(spec, resolve_timeout_in_child=True), dispatch.HookSpec("next.py", None),
            )
            dispatch.main()
        """)
        for invalid in ("", "{", '"soon"'):
            with self.subTest(deadline=invalid):
                result = self.run_python(["-c", driver, "stop", invalid], {})
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertEqual(parsed_output(result.stdout), {
                    "systemMessage": "fixture.py hook error: Invalid hook report.",
                    "additionalContext": "next hook ran",
                })


class ShowrunnerGuardDispatchTests(GuardFixture):
    def test_linux_hosts_use_local_enrollment_and_titles_without_ssh(self) -> None:
        record = self.home / ".local/state/staff/staff.json"
        record.parent.mkdir(parents=True, exist_ok=True)
        _ = record.write_bytes(Path(self.environment["STAFF_FILE"]).read_bytes())
        config = Path(self.environment["CONF_DIR"]) / "machines.conf"
        _ = write_config_fixture(config)
        _ = config.write_text(config.read_text().replace("natedev.hosts=natedev", "natedev.hosts=natedev staff-alternate"))
        driver = textwrap.dedent("""
            import json, os, sys
            from unittest.mock import patch
            from scripts.agents import remote
            from scripts.hooks import herdr_tab_title, showrunner_guard_deadline as quick
            from scripts.herdr.missing_binary import MISSING_HERDR_BIN
            from scripts.lib import machines
            from scripts.production import staff

            os.environ.pop("STAFF_FILE")
            session = json.load(sys.stdin)["session_id"]
            environment = {"HERDR_PANE_ID": "w1:p1", "HERDR_SESSION": "agents"}
            with (
                patch.object(remote, "local_machine", return_value=sys.argv[1]),
                patch.object(machines, "_platform", return_value="linux"),
                patch.object(staff, "_remote", side_effect=OSError("SSH unavailable")) as ssh,
                patch.object(herdr_tab_title.herdr, "shared_session", return_value="agents"),
                patch.object(herdr_tab_title.herdr, "herdr_binary", return_value=MISSING_HERDR_BIN),
                patch.object(herdr_tab_title.herdr.Herdr, "retitle", return_value=True) as retitle,
            ):
                assert staff.is_owner()
                row = staff.by_current_session(session)
                assert row is not None and row.kind == "showrunner", row
                member = quick.local_guard_candidate(session)
                assert isinstance(member, quick.MatchingShowrunner), member
                assert staff.StaffRow.from_json(member.fields) == row
                assert herdr_tab_title.sync({"session_id": session}, environment)
                retitle.assert_called_once_with("w1:p1", row.name, tab=True)
                ssh.assert_not_called()
        """)
        for host in ("staff-alternate", "mac-linux-guest"):
            with self.subTest(host=host):
                result = self.run_fixture(["-c", driver, host], {"session_id": self.session_id})
                self.assert_allow(result)

    def test_local_guard_defers_malformed_rows_to_the_authority(self) -> None:
        record = Path(self.environment["STAFF_FILE"])
        document = cast(dict[str, object], json.loads(record.read_text()))
        original = cast(list[dict[str, object]], document["rows"])
        legacy = next(row for row in original if row["current_session"] == self.legacy_session)
        for invalid, error in (
            ({"kind": "unit"}, "staff row must contain id, kind, name and parent"),
            ({**legacy, "parent": 1}, "invalid staff parent id"),
        ):
            with self.subTest(row=invalid):
                remaining = [row for row in original if row["id"] != invalid.get("id")]
                _ = record.write_text(json.dumps({**document, "rows": [*remaining, invalid]}))
                result = self.run_front("dispatch", "Edit", {"file_path": str(self.main / "source.py")},
                                        session_id=self.legacy_session)
                self.assert_unknown(result, "identity")
                self.assertIn(error, result.stderr)

    def test_local_guard_defers_a_legacy_showrunner_with_a_duplicate_unit_session(self) -> None:
        record = Path(self.environment["STAFF_FILE"])
        document = cast(dict[str, object], json.loads(record.read_text()))
        rows = cast(list[dict[str, object]], document["rows"])
        owner = next(row for row in rows if row["current_session"] == self.session_id)
        unit = {"kind": "unit", "id": fixture_runtime_id("duplicate-unit"), "name": "duplicate-unit",
                "parent": owner["id"], "unit_type": "direct", "current_session": self.legacy_session}
        for duplicate_rows in ([*rows, unit], [unit, *rows]):
            _ = record.write_text(json.dumps({**document, "rows": duplicate_rows}))
            result = self.run_front("dispatch", "Edit", {"file_path": str(self.main / "source.py")},
                                    session_id=self.legacy_session)
            self.assert_unknown(result, "identity")
            self.assertIn(f"duplicate current session: {self.legacy_session}", result.stderr)

    def test_guard_child_faults_refuse_only_calls_with_known_protected_scope(self) -> None:
        driver = textwrap.dedent("""
            import os, sys, time
            from scripts.hooks import hook_dispatch as dispatch, showrunner_guard as guard

            child_fault = sys.argv.pop()
            if child_fault == "timeout":
                dispatch.ShowrunnerGuardHook.timeout = property(lambda self: 0.1)

            def failed_pipe():
                raise OSError("fixture pipe error")

            if child_fault in ("setup", "scope timeout"):
                dispatch.os.pipe = failed_pipe
            if child_fault == "scope timeout":
                original_scope = guard._scope

                def delayed_scope(*args):
                    time.sleep(0.3)
                    return original_scope(*args)

                guard._scope = delayed_scope

            def fail_guard(path):
                if child_fault == "timeout":
                    time.sleep(60)
                elif child_fault == "exit":
                    raise RuntimeError("fixture child error")
                elif child_fault == "no report":
                    os._exit(0)
                elif child_fault == "nonfinite":
                    print('{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny",'
                          '"permissionDecisionReason":"fixture"}, "extension":1e400}')
                else:
                    print('{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow"}}')

            dispatch._execute = fail_guard
        """) + GUARD_DRIVER
        protected = {"file_path": str(self.main / "commands" / "new.md")}
        outside = {"file_path": str(self.outside / "note.md")}
        config = self.main / "config/showrunner_write_guard.conf"
        defaults = config.read_text()
        legacy_doc = self.main / "legacy-production-live.md"
        legacy_contents = legacy_doc.read_bytes()
        for fault, inputs, session, refusal, unknown, detail in (
            ("timeout", protected, self.session_id, True, "", "The hook exceeded its deadline."),
            ("exit", protected, self.session_id, True, "", "fixture child error"),
            ("no report", protected, self.session_id, True, "", "The hook exited without a report."),
            ("setup", protected, self.session_id, True, "", "fixture pipe error"),
            ("scope timeout", protected, self.session_id, False, "target", "fixture pipe error"),
            ("invalid", protected, self.session_id, True, "", "The hook returned an invalid result."),
            ("nonfinite", protected, self.session_id, True, "", "The hook returned an invalid result."),
            ("exit", outside, self.session_id, False, "", "fixture child error"),
            ("exit", protected, self.legacy_session, False, "", "fixture child error"),
            ("exit", {}, self.session_id, False, "target", "fixture child error"),
            ("exit", protected, "", False, "identity", "fixture child error"),
        ):
            with self.subTest(fault=fault, inputs=inputs, session=session):
                _ = config.write_text(defaults.replace("policy_timeout_seconds=2", "policy_timeout_seconds=0.05")
                                      if fault == "scope timeout" else defaults)
                if session == self.legacy_session:
                    # Keep enrollment unknown until the fault check uses the fixture resolver.
                    legacy_doc.unlink()
                try:
                    result = self.run_fixture(["-c", driver, "dispatch", json.dumps(self.fixtures), "", fault], {
                        "session_id": session, "cwd": str(self.main), "tool_name": "Edit", "tool_input": inputs,
                    })
                finally:
                    if session == self.legacy_session:
                        _ = legacy_doc.write_bytes(legacy_contents)
                if refusal:
                    self.assertEqual((result.returncode, result.stdout), (2, ""))
                    self.assertIn("The showrunner guard hook failed for a protected call.", result.stderr)
                    self.assertIn(detail, result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    output = parsed_output(result.stdout)
                    self.assertNotIn("hookSpecificOutput", output)
                    self.assertIn(detail, str(output["systemMessage"]))
                    if unknown:
                        self.assertIn(f"showrunner guard: unknown {unknown}:", result.stderr)
                        if fault == "scope timeout":
                            self.assertIn("The guard scope check exceeded the policy timeout.", result.stderr)
                    else:
                        self.assertEqual(result.stderr, "")
        with self.subTest(fault="stalled document"), self.stalled_document():
            result = self.run_front("dispatch", "Edit", protected)
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertIn("The showrunner guard hook failed for a protected call.", result.stderr)
            self.assertIn("The local enrollment check exceeded its deadline.", result.stderr)
        with self.subTest(fault="alarm during cleanup"):
            driver = textwrap.dedent("""
                import json, signal, sys
                from scripts.hooks import showrunner_guard_deadline as guard
                from scripts.hooks.showrunner_guard_deadline import can_set_alarm

                setitimer = signal.setitimer
                previous_calls = []
                disarms = []

                def previous(*args):
                    previous_calls.append(args)

                def disarm(timer, seconds):
                    result = setitimer(timer, seconds)
                    if seconds == 0:
                        disarms.append(timer)
                        signal.raise_signal(signal.SIGALRM)
                    return result

                signal.signal(signal.SIGALRM, previous)
                signal.setitimer = disarm
                result = guard.check_local_enrollment(json.load(sys.stdin)["session_id"])
                assert result is guard.GuardEnrollmentCheck.UNENROLLED, result
                assert signal.getsignal(signal.SIGALRM) is previous
                assert disarms == [signal.ITIMER_REAL], disarms
                assert not previous_calls, previous_calls
                assert can_set_alarm()
            """)
            self.assert_allow(self.run_fixture(["-c", driver], {"session_id": self.legacy_session}))

    def test_unreadable_machine_configuration_gives_an_identity_fault(self) -> None:
        default_record = self.home / ".local/state/staff/staff.json"
        default_record.parent.mkdir(parents=True, exist_ok=True)
        _ = default_record.write_bytes(Path(self.environment["STAFF_FILE"]).read_bytes())
        (Path(self.environment["CONF_DIR"]) / "machines.conf").mkdir()
        driver = textwrap.dedent("""
            import os, sys
            from scripts.hooks import showrunner_guard_deadline as quick

            os.environ.pop("STAFF_FILE")
            session = sys.argv.pop()
            result = quick.check_local_enrollment(session)
            assert isinstance(result, quick.Unknown) and result.scope == "identity", result
        """) + GUARD_DRIVER
        codex = str(HOOKS / "pre-tool-use-showrunner-guard-codex.py")
        diagnostics: list[str] = []
        for front, tool in (("dispatch", "Edit"), ("claude", "Edit"), (codex, "Bash")):
            with self.subTest(front=front):
                result = self.run_fixture(["-c", driver, front, json.dumps(self.fixtures), "", self.session_id], {
                    "session_id": self.session_id, "tool_name": tool, "cwd": str(self.main),
                    "tool_input": {"file_path": str(self.main / "commands/new.md"), "command": "git add source.py"},
                })
                self.assert_unknown(result, "identity")
                self.assertIn("machines.conf", result.stderr)
                diagnostics.append(result.stderr)
        self.assertEqual(len(diagnostics), 3)
        self.assertEqual(len(set(diagnostics)), 1, diagnostics)

    def test_fixture_registration_delivers_guard_decisions_for_matching_tools(self) -> None:
        target = self.main / "commands/new.md"
        cases: tuple[tuple[str, dict[str, object]], ...] = (
            ("Edit", {"file_path": str(target)}),
            ("Write", {"file_path": str(target)}),
            ("NotebookEdit", {"notebook_path": str(target.with_suffix(".ipynb"))}),
            ("MultiEdit", {"file_path": str(target), "edits": []}),
            ("Bash", {"command": "git add source.py"}),
            ("Agent", {"subagent_type": "Explore"}),
        )
        for tool, fields in cases:
            with self.subTest(tool=tool):
                reason = self.assert_deny(self.run_front("dispatch", tool, fields))
                if tool == "Agent":
                    self.assertIn(AGENT_REASON, reason)
        self.assert_allow(self.run_front("dispatch", "Read", {"file_path": str(target)}))
        self.assert_unknown(self.run_front("dispatch", "Bash", {}), "target")
        driver = textwrap.dedent("""
            import builtins, os, sys
            from scripts.hooks import hook_dispatch as dispatch

            host = sys.argv.pop()
            run_dispatch = dispatch.main
            import_module = builtins.__import__

            def refuse_staff_import(name, globals=None, locals=None, fromlist=(), level=0):
                if name == "scripts.production.staff" or (name == "scripts.production" and "staff" in fromlist):
                    raise AssertionError("The unenrolled check must skip the staff import.")
                return import_module(name, globals, locals, fromlist, level)

            def run_without_guard():
                if host == "unenrolled Mac":
                    from scripts.lib import machines
                    machines._platform = lambda: "darwin"
                    os.environ.pop("STAFF_FILE")
                builtins.__import__ = refuse_staff_import
                run_dispatch()

            def unexpected_child(*args, **kwargs):
                raise AssertionError("The guard must skip its child for an unenrolled session.")

            dispatch.run_hook = unexpected_child
            dispatch.main = run_without_guard
        """) + GUARD_DRIVER
        _ = write_config_fixture(Path(self.environment["CONF_DIR"]) / "machines.conf")
        for host, session in (
            ("unenrolled Mac", self.session_id),
            ("local producer", self.producer_session),
            ("local legacy showrunner", self.legacy_session),
            ("unregistered local session", "unregistered-session"),
        ):
            for front in ("dispatch", "dispatch post"):
                with self.subTest(host=host, front=front):
                    result = self.run_fixture(["-c", driver, front, json.dumps(self.fixtures), "", host], {
                        "session_id": session, "tool_name": "Edit", "cwd": str(self.main),
                        "tool_input": {"file_path": str(target)},
                    })
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assert_allow(result)
        with self.subTest(fault="malformed staff row"), self.malformed_staff_row():
            result = self.run_front("dispatch", "Edit", {"file_path": str(target)}, session_id="unregistered-session")
            self.assert_unknown(result, "identity")
            self.assertIn("staff row must be an object", result.stderr)
        with self.subTest(other_hook="refuses"):
            _ = (self.root / "refusing_hook.py").write_text(
                "import sys\nprint('fixture hook refuses', file=sys.stderr)\nraise SystemExit(2)\n"
            )
            result = self.run_front("dispatch with refusal", "Bash", {})
            self.assertEqual((result.returncode, result.stdout), (2, ""), result.stderr)
            self.assertIn("fixture hook refuses", result.stderr.splitlines())
            diagnostics = [line for line in result.stderr.splitlines() if line.startswith("showrunner guard:")]
            self.assertEqual(len(diagnostics), 1, result.stderr)
            self.assertRegex(diagnostics[0], r"^showrunner guard: unknown target: .+$")


def tearDownModule() -> None:
    BYTECODE.cleanup()


if __name__ == "__main__":
    _ = unittest.main()

"""The registered turn hooks record declared waits against fixture run history."""

from __future__ import annotations

from scripts.agents import remote

import importlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast
from unittest import mock
from scripts.lib import unit_runs
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.socket_test_support import short_socket_directory
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.hooks.conversation_pause_test_support import ConversationPauseFixture, retain_children
from scripts.message import send
from scripts.production import staff
from scripts.production.staff_test_support import fixture_member, fixture_runtime_id, fixture_worker, isolated_staff_file, recorded_unit
from scripts.production.test_holds import write_holds_config
from scripts.herdr.missing_binary import MISSING_HERDR_BIN


HOOKS = Path(__file__).resolve().parent
SESSION = fixture_runtime_id("wait-director")
SHOWRUNNER_SESSION = fixture_runtime_id("wait-showrunner")
STOP = "stop-direct-continue.py"
PROMPT = "user-prompt-submit-conversation-pause.py"
HOLDS_ONLY_REPLY = {"hookSpecificOutput": {
    "hookEventName": "UserPromptSubmit",
    "additionalContext": "Holds in force: none. A limit on workers in a message is not valid.",
}}
# The hook deadline forks the test process for each in-process hook call, and the forked worker
# keeps no import. Import the hook work's modules once, so that each worker gets them at no cost.
HOOK_WORK_MODULES = (
    "scripts.direct.progress_history", "scripts.hooks.compaction_marker", "scripts.hooks.conversation_pause",
    "scripts.hooks.goal_card", "scripts.hooks.mac_files", "scripts.hooks.pause_record",
    "scripts.hooks.review_hold_delivery", "scripts.message.review_hold",
)


def setUpModule() -> None:
    # pass_record reads HOME at import. Each fixture home has no configuration, and this home has none.
    with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}):
        for name in HOOK_WORK_MODULES:
            _ = importlib.import_module(name)


@dataclass(frozen=True)
class DirectorWaitFixture:
    root: Path
    run: Path
    history: Path
    environment: dict[str, str]
    execution: Literal["direct", "process"] = "direct"

    def call(self, hook: str, fields: dict[str, object], at: int) -> None:
        script = self.root / "session_lookup.py"
        environment = {**self.environment, "UNIT_NOW_EPOCH": str(at)}
        payload = json.dumps({"session_id": SESSION, **fields})
        if self.execution == "process":
            result = subprocess.run(
                [sys.executable, str(script), str(HOOKS / hook)],
                input=payload, text=True, capture_output=True, check=True,
                timeout=TEST_HANG_GUARD_SECS, env=environment, cwd=self.root,
            )
        else:
            entry = ConversationPauseFixture()
            entry.root = self.root
            children: list[subprocess.Popen[str] | subprocess.Popen[bytes]] = []
            handler = signal.getsignal(signal.SIGALRM)
            timer = signal.getitimer(signal.ITIMER_REAL)
            try:
                with mock.patch.object(subprocess, "Popen", retain_children(subprocess.Popen, children)):
                    result = entry.execute_script(script, [str(HOOKS / hook)], environment, payload)
                result.check_returncode()
                result.stdout += (self.root / "hook.stdout").read_text()
                result.stderr += (self.root / "hook.stderr").read_text()
            finally:
                for child in children:
                    _ = child.wait(timeout=TEST_HANG_GUARD_SECS)
                _ = signal.signal(signal.SIGALRM, handler)
                _ = signal.setitimer(signal.ITIMER_REAL, *timer)
        if result.stderr:
            raise AssertionError(f"unexpected hook output: {result.stdout} {result.stderr}")
        if hook == PROMPT and "agent_id" not in fields:
            if not result.stdout or cast(object, json.loads(result.stdout)) != HOLDS_ONLY_REPLY:
                raise AssertionError(f"unexpected prompt output: {result.stdout!r}")
        elif result.stdout:
            raise AssertionError(f"unexpected hook output: {result.stdout}")

    def events(self) -> list[dict[str, object]]:
        return [cast(dict[str, object], json.loads(line)) for line in self.history.read_text().splitlines()]

    def wait_events(self) -> list[dict[str, object]]:
        return [event for event in self.events() if str(event.get("event_type")).startswith("wait_")]

    def message(self, body: str, *, address: str = "uds:/fixture/showrunner/socket", name: str = "another-name") -> str:
        return f'<cross-session-message from="{address}" from-name="{name}">{body}</cross-session-message>'


@contextmanager
def director_wait_fixture(*, execution: Literal["direct", "process"] = "direct") -> Generator[DirectorWaitFixture]:
    with short_socket_directory("turn-wait-") as temporary, ExitStack() as resources:
        root = Path(temporary)
        state_home = root / "state"
        state_home.mkdir()
        _ = (state_home / "holds.json").write_text("[]", encoding="utf-8")
        config = root / "config"
        _ = shutil.copytree(HOOKS.parents[1] / "config", config)
        write_holds_config(config)
        _ = resources.enter_context(mock.patch.object(unit_runs, "RUN_ROOT", root / "unit"))
        run = root / "unit" / "run"
        run.mkdir(parents=True)
        history = root / "history" / "runs" / "run.jsonl"
        history.parent.mkdir(parents=True)
        phase: dict[str, object] = {"id": "6", "instance_id": "original-six", "title": "Wait hooks",
                                    "status": "active", "started_at": 1000}
        state: dict[str, object] = {"run_id": "run", "history_file": str(history), "working_dir": str(root),
                                    "worktree": "fixture-unit", "open_phases": [phase],
                                    "main_agent": {"session_id": SESSION}, "pass": {},
                                    "unit": "fixture-unit", "project_plan_doc": "plan.md"}
        _ = (root / "plan.md").write_text('> **Production: wait-production** — unit `fixture-unit`; production doc `production.md`\n')
        _ = (run / "progress_history_state.json").write_text(json.dumps(state))
        _ = history.write_text(json.dumps({"schema_version": 1, "event_type": "phase_started", "run_id": "run",
                                          "phase_id": "6", "phase_instance_id": "original-six",
                                          "timestamp_epoch": 1000, "wait_coverage": {"state": "Recorded"}}) + "\n")
        true_command = shutil.which("true")
        false_command = shutil.which("false")
        if true_command is None or false_command is None:
            raise RuntimeError("wait-hook fixtures need true and false on PATH")
        notifier = root / "notifier" / "showrunner-wait-production"
        notifier.mkdir(parents=True)
        document = root / "wait-production.md"
        _ = document.write_text("Fixture production\n")
        _ = (notifier / "conf").write_text(
            f"TARGET=session:{SHOWRUNNER_SESSION}\nCHECK=zsh /scripts/production_check.sh expected-showrunner\n")
        staff_environment: dict[str, str] = {}
        resources.enter_context(isolated_staff_file(root / "staff.json", staff_environment))
        _ = fixture_member("showrunner", name="expected-showrunner",
                           runtime_id=SHOWRUNNER_SESSION, doc=staff.LiveDoc(remote.local_machine(), document))
        owner = recorded_unit("expected-showrunner", "fixture-unit", root, document, plan="plan.md")
        owner = staff.update_current_session(owner.id, staff.native_id(SESSION))
        _ = staff.set_run(owner.id, staff.OpenRun(run))
        state["owner_staff_id"] = owner.id
        _ = (run / "progress_history_state.json").write_text(json.dumps(state))
        sessions = root / "sessions"
        sessions.mkdir()
        for index, name in enumerate(("expected-showrunner", "claude-build-followups-other", "claude-one", "claude-two", "postmaster")):
            if index:
                _ = fixture_member("producer", name=name, runtime_id=fixture_runtime_id(f"peer-{index}"))
            connection = resources.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            address = str(root / f"socket-{index}")
            connection.bind(address)
            _ = (sessions / (f"{os.getpid()}.json" if index == 0 else f"peer-{index}.json")).write_text(json.dumps(
                {"pid": os.getpid(), "sessionId": SHOWRUNNER_SESSION if index == 0 else fixture_runtime_id(f"peer-{index}"),
                 "name": name, "messagingSocketPath": address, "updatedAt": 1, "tmux": "", "formerNames": []}))
        _ = (root / "current_socket").write_text("/fixture/showrunner/socket")
        session_lookup = root / "session_lookup.py"
        _ = session_lookup.write_text("\n".join((
            "import runpy, sys",
            "from pathlib import Path",
            f"with open({str(HOOKS.parent / 'lib/package_root.py')!r}) as package_root: exec(package_root.read(), {{'__file__': package_root.name}})",
            "from scripts.message import sessions",
            "from unittest.mock import patch",
            "read_sessions = sessions.live_sessions",
            "def fixture_sessions():",
            "    records = read_sessions()",
            "    for record in records:",
            f"        if record['sessionId'] == {SHOWRUNNER_SESSION!r}:",
            f"            record['messagingSocketPath'] = Path({str(root / 'current_socket')!r}).read_text()",
            "    return records",
            "sys.argv = sys.argv[1:]",
            "from contextlib import ExitStack, redirect_stderr, redirect_stdout",
            "with ExitStack() as stack:",
            # The supervised child needs streams that the parent can read after the fork.
            f"    if {execution == 'direct'}:",
            "        for target, redirect in [('hook.stdout', redirect_stdout), ('hook.stderr', redirect_stderr)]:",
            "            stack.enter_context(redirect(stack.enter_context(open(target, 'w'))))",
            "    stack.enter_context(patch.object(sessions, 'live_sessions', side_effect=fixture_sessions))",
            "    runpy.run_path(sys.argv[0], run_name='__main__')",
            "",
        )))
        environment = {
            "PATH": os.environ.get("PATH", ""), "HOME": str(root), "XDG_STATE_HOME": str(state_home),
            "CONF_DIR": str(config),
            "UNIT_HISTORY_DIR": str(root / "history"), "UNIT_SYNC_WRITES": "0",
            "SCRATCH_ROOT": str(root / "scratch"),
            "CLAUDE_PROBE_SESSION": "0", "CLAUDE_CODE_SESSION_ID": SESSION,
            "CONVERSATION_PAUSE_STATE_DIR": str(root / "pause"), "NOTIFIER_STATE_DIR": str(root / "notifier"),
            "SHOWRUNNER_STATE_DIR": str(root / "showrunner"), "ESCALATE_STATE_DIR": str(root / "escalate"),
            "CONVERSATION_PAUSE_SESSIONS": false_command, "CONVERSATION_PAUSE_SEND": false_command,
            "CONVERSATION_PAUSE_NOTIFIER": false_command, "AUTO_SILENCE_COMMAND": true_command,
            "CONVERSATION_PAUSE_HOOK_BUDGET": "25",
            "SHOWRUNNERS_SESSIONS": str(session_lookup), "NOTIFIER_SESSIONS_DIR": str(sessions),
            "STAFF_FILE": staff_environment["STAFF_FILE"], "HERDR_BIN": MISSING_HERDR_BIN,
        }
        yield DirectorWaitFixture(root, run, history, environment, execution)


class DirectorTurnWaitHookTests(unittest.TestCase):
    def test_fixed_worker_address_matches_its_current_session(self) -> None:
        with director_wait_fixture() as fixture:
            runs = fixture.root / "unit-runs"
            worker_run = runs / "supplier-run"
            worker_run.mkdir(parents=True)
            parent, = staff.local_snapshot().find(kind="unit")
            worker = fixture_worker("supplier-fix", parent.id,
                                    backend=staff.CodexBackend(fixture.root / "codex"))
            write_text_atomic(worker_run / unit_runs.STATE_FILE, json.dumps({"owner_staff_id": parent.id}))
            _ = staff.rename(worker.id, "renamed-supplier")
            fixture.environment["UNIT_RUN_ROOT"] = str(runs)
            supplier = f"worker:supplier-run/{worker.id}"
            fixture.call(STOP, {"last_assistant_message": "blocked: waiting on " + supplier}, 1010)
            fixture.call(PROMPT, {"prompt": fixture.message("Ready", address="codex:another-thread", name=supplier)}, 1020)
            self.assertEqual(len(fixture.wait_events()), 1)
            fixture.call(PROMPT, {"prompt": fixture.message("Ready", address=f"codex:{worker.current_session}")}, 1040)
            self.assertEqual(fixture.wait_events()[-1]["event_type"], "wait_finished")

    def test_final_decision_and_gate_lines_start_one_user_wait_and_allow_the_stop(self) -> None:
        for final_line in ("decision: approve the checkpoint", "— gate: phase ready"):
            with self.subTest(final_line=final_line), director_wait_fixture(execution="process") as fixture:
                fields: dict[str, object] = {"last_assistant_message": f"Checks complete.\n\n{final_line}\n",
                                            "stop_hook_active": True,
                                            "background_tasks": [{"status": "running"}]}
                fixture.call(STOP, fields, 1010)
                fixture.call(STOP, fields, 1020)
                waits = fixture.wait_events()
                self.assertEqual(len(waits), 1)
                wait = waits[0]
                self.assertEqual((wait["wait_kind"], wait["wait_reason"], wait["phase_instance_id"]),
                                 ("WaitingForUser", final_line.removeprefix("— "), "original-six"))
                marker = cast(dict[str, object], json.loads((fixture.run / "turn_wait.json").read_text()))
                self.assertEqual(marker["wait_id"], wait["wait_id"])

    def test_supplier_wait_only_finishes_on_its_current_address(self) -> None:
        for final_line, sender, address in (
            ("blocked: waiting on the showrunner to merge", "showrunner:expected-showrunner", "/fixture/showrunner/socket"),
            ("blocked: waiting on claude-build-followups-other", "claude-build-followups-other", "socket-1"),
            ("blocked: waiting on session:" + fixture_runtime_id("peer-1"), "session:" + fixture_runtime_id("peer-1"), "socket-1"),
        ):
            with self.subTest(final_line=final_line), director_wait_fixture() as fixture:
                fixture.call(STOP, {"last_assistant_message": final_line}, 1010)
                fixture.call(PROMPT, {"prompt": fixture.message("Review complete.", address="uds:/another/socket", name="expected-showrunner")}, 1020)
                self.assertEqual(len(fixture.wait_events()), 1)
                origin = "uds:" + (address if address.startswith("/") else str(fixture.root / address))
                fixture.call(PROMPT, {"prompt": fixture.message("Complete.", address=origin)}, 1040)
                fixture.call(PROMPT, {"prompt": fixture.message("Again.", address=origin)}, 1050)
                waits = fixture.wait_events()
                self.assertEqual([wait["event_type"] for wait in waits], ["wait_started", "wait_finished"])
                self.assertEqual(waits[0]["expected_supplier"], {"state": "NamedSupplier", "address": sender})
                self.assertEqual(waits[0]["wait_id"], waits[1]["wait_id"])
                self.assertEqual(cast(dict[str, object], waits[1]["wait_end"])["epoch"], 1040)
                self.assertFalse((fixture.run / "turn_wait.json").exists())

    def test_user_wait_ignores_notices_and_peers_until_typed_input(self) -> None:
        with director_wait_fixture() as fixture:
            fixture.call(STOP, {"last_assistant_message": "decision: approve?"}, 1010)
            for prompt in ('<cross-session-message from-name="timer">Tick.</cross-session-message>',
                           '<task-notification>done</task-notification>',
                           '<cross-session-message from-name="peer">Complete.</cross-session-message>'):
                fixture.call(PROMPT, {"prompt": prompt}, 1020)
                self.assertEqual(len(fixture.wait_events()), 1)
            fixture.call(PROMPT, {"prompt": "Approved."}, 1040)
            self.assertEqual(fixture.wait_events()[-1]["event_type"], "wait_finished")

    def test_only_expected_showrunner_can_relay_the_users_decision(self) -> None:
        relay = "From the user (via the showrunner): Approved."
        multiline = send.Message(SESSION, "expected-showrunner\nProduction", "Decision\n\nTag: 01234567", relay, None,
                                 shown_sender="expected-showrunner · showrunner\nProduction",
                                 sent_header="\nSent: 01:12 EST")
        delivery = send.delivered_text(multiline, "abcdef12")
        self.assertEqual(delivery, "expected-showrunner Production: Decision  Tag: 01234567\n"
                         + "Sender native id: unavailable\nShown sender: expected-showrunner · showrunner Production\n"
                         + "Sent: 01:12 EST\nTag: abcdef12\n\n" + relay)
        for text in (
            relay,
            "expected-showrunner: Decision\nSender native id: unavailable\nTag: abcdef12\n\n" + relay,
            "expected-showrunner: Decision\nSender native id: session:showrunner\n"
            + "Shown sender: expected-showrunner · showrunner\nTag: abcdef12\n\n" + relay,
            "expected-showrunner: Decision\nSender native id: unavailable\nSent: 01:12 EST\nTag: abcdef12\n\n" + relay,
            delivery,
        ):
            with self.subTest(text=text), director_wait_fixture() as fixture:
                fixture.call(STOP, {"last_assistant_message": "decision: approve?"}, 1010)
                fixture.call(PROMPT, {"prompt": fixture.message(text, address="uds:/another/socket", name="expected-showrunner")}, 1020)
                self.assertEqual(len(fixture.wait_events()), 1)
                fixture.call(PROMPT, {"prompt": fixture.message(text)}, 1040)
                self.assertEqual(fixture.wait_events()[-1]["event_type"], "wait_finished")

    def test_showrunner_restart_uses_its_new_address_from_the_plan_production(self) -> None:
        with director_wait_fixture() as fixture:
            fixture.call(STOP, {"last_assistant_message": "blocked: waiting on the showrunner to merge"}, 1010)
            _ = (fixture.root / "current_socket").write_text("/fixture/restarted/socket")
            fixture.call(PROMPT, {"prompt": fixture.message("Old socket")}, 1020)
            self.assertEqual(len(fixture.wait_events()), 1)
            fixture.call(PROMPT, {"prompt": fixture.message("Merged", address="uds:/fixture/restarted/socket", name="new-showrunner-name")}, 1040)
            self.assertEqual(fixture.wait_events()[-1]["event_type"], "wait_finished")

    def test_postmaster_forwarded_reply_leaves_the_wait_open_with_or_without_its_log(self) -> None:
        for declaration in ("decision: approve?", "blocked: waiting on the showrunner"):
            for log_exists in (False, True):
                with self.subTest(declaration=declaration, log_exists=log_exists), director_wait_fixture() as fixture:
                    supplier_socket = str(fixture.root / "socket-0")
                    _ = (fixture.root / "current_socket").write_text(supplier_socket)
                    fixture.call(STOP, {"last_assistant_message": declaration}, 1010)
                    started, = fixture.wait_events()
                    reply = "From the user (via the showrunner): Approved."
                    text = f"renamed-showrunner (answer to director): {reply}\n\nTag: 1020000-1"
                    postmaster = fixture.root / "state/message/postmaster"
                    (postmaster / "replies").mkdir(parents=True)
                    _ = (postmaster / "heartbeat.json").write_text(json.dumps({"session_id": "peer-4"}))
                    if log_exists:
                        _ = (postmaster / "replies/1020000-1.json").write_text(json.dumps({
                            "socket": "uds:" + supplier_socket, "at_ms": 1020000,
                            "body": reply, "forwarded": [SESSION]}))
                    message = fixture.message(text, address="uds:" + str(fixture.root / "socket-4"), name="postmaster")
                    fixture.call(PROMPT, {"prompt": message}, 1020)
                    self.assertEqual(fixture.wait_events(), [started])
                    self.assertTrue((fixture.run / "turn_wait.json").exists())
                    fixture.call(PROMPT, {"prompt": fixture.message(reply, address="uds:" + supplier_socket)}, 1030)
                    finished = fixture.wait_events()[-1]
                    self.assertEqual((finished["event_type"], finished["wait_id"]), ("wait_finished", started["wait_id"]))

    def assert_forwarded_reply_wait_outcome(
        self, *, finishes: bool, forward: str = "pending",
        record_count: int = 1, transport_newlines: bool = False,
        sender_index: int = 4, declaration: str = "blocked: waiting on the showrunner",
        reply: str = "The checkpoint is merged.", first_sender: str = "another-director", **record_changes: object,
    ) -> None:
        with director_wait_fixture() as fixture:
            supplier_socket = str(fixture.root / "socket-0")
            _ = (fixture.root / "current_socket").write_text(supplier_socket)
            fixture.call(STOP, {"last_assistant_message": declaration}, 1010)
            started, = fixture.wait_events()
            marker = (fixture.run / "turn_wait.json").read_bytes()
            replies = fixture.root / "state/message/postmaster/replies"
            replies.mkdir(parents=True)
            record: dict[str, object] = {
                "at_ms": 1020000, "socket": "uds:" + supplier_socket,
                "name": "renamed-showrunner", "session_id": SHOWRUNNER_SESSION,
                "senders": [first_sender, "director"], "body": reply,
                # This director is the second intended recipient. The reply's
                # filename counter and each forward's suffix are independent.
                "targets": ["another-director", SESSION],
                "forward": forward, "forwarded": [], **record_changes,
            }
            for index in range(record_count):
                _ = (replies / f"1020000-{index + 1}.json").write_text(json.dumps(record))
            text = f"renamed-showrunner (answer to one of {first_sender}, director): {reply}\n\nTag: 1020000-7"
            if transport_newlines:
                text = "\n" + text + "\n"
            message = fixture.message(text, address="uds:" + str(fixture.root / f"socket-{sender_index}"),
                                      name="postmaster")
            fixture.call(PROMPT, {"prompt": message}, 1020)
            if finishes:
                # A repeated delivery must not finish another wait or append
                # another finish to this one.
                fixture.call(PROMPT, {"prompt": message}, 1030)
                waits = fixture.wait_events()
                self.assertEqual([wait["event_type"] for wait in waits], ["wait_started", "wait_finished"])
                self.assertEqual(waits[1]["wait_id"], started["wait_id"])
                self.assertEqual(waits[1]["phase_instance_id"], started["phase_instance_id"])
                self.assertEqual(cast(dict[str, object], waits[1]["wait_end"])["epoch"], 1020)
                self.assertFalse((fixture.run / "turn_wait.json").exists())
            else:
                self.assertEqual(fixture.wait_events(), [started])
                self.assertEqual((fixture.run / "turn_wait.json").read_bytes(), marker)
                # Rejection must leave the original wait usable by its actual
                # supplier (or the expected showrunner's user-decision relay).
                direct_reply = ("From the user (via the showrunner): Approved."
                                if declaration.startswith("decision:") else reply)
                fixture.call(PROMPT, {"prompt": fixture.message(direct_reply, address="uds:" + supplier_socket)}, 1040)
                waits = fixture.wait_events()
                self.assertEqual([wait["event_type"] for wait in waits], ["wait_started", "wait_finished"])
                self.assertEqual(waits[1]["wait_id"], started["wait_id"])
                self.assertFalse((fixture.run / "turn_wait.json").exists())

    def test_pending_postmaster_record_ends_supplier_wait_before_forward_confirmation(self) -> None:
        for first_sender in ("another-director", "Planning (EU): primary"):
            with self.subTest(first_sender=first_sender):
                self.assert_forwarded_reply_wait_outcome(finishes=True, first_sender=first_sender)

    def test_pending_forward_with_transport_newlines_preserves_original_body_newlines(self) -> None:
        self.assert_forwarded_reply_wait_outcome(
            finishes=True, transport_newlines=True, reply="\nThe checkpoint is merged.\n\n")

    def test_done_postmaster_record_ends_supplier_wait_without_confirmed_targets(self) -> None:
        self.assert_forwarded_reply_wait_outcome(finishes=True, forward="done")

    def test_missing_postmaster_record_leaves_supplier_wait_open(self) -> None:
        self.assert_forwarded_reply_wait_outcome(finishes=False, record_count=0)

    def test_two_matching_postmaster_records_leave_supplier_wait_open(self) -> None:
        self.assert_forwarded_reply_wait_outcome(finishes=False, record_count=2)

    def test_postmaster_record_for_another_socket_leaves_supplier_wait_open(self) -> None:
        self.assert_forwarded_reply_wait_outcome(finishes=False, socket="uds:/stale/supplier")

    def test_postmaster_record_for_another_body_leaves_supplier_wait_open(self) -> None:
        self.assert_forwarded_reply_wait_outcome(finishes=False, body="A different answer.")

    def test_confirmed_forward_does_not_replace_intended_target_membership(self) -> None:
        self.assert_forwarded_reply_wait_outcome(
            finishes=False, forward="done", targets=["another-director"], forwarded=[SESSION])

    def test_another_outer_sender_cannot_reuse_a_valid_postmaster_record(self) -> None:
        self.assert_forwarded_reply_wait_outcome(finishes=False, sender_index=1)

    def test_verified_forwarded_supplier_answer_does_not_end_a_user_wait(self) -> None:
        self.assert_forwarded_reply_wait_outcome(finishes=False, declaration="decision: approve?")

    def test_verified_forwarded_showrunner_user_relay_ends_the_user_wait(self) -> None:
        self.assert_forwarded_reply_wait_outcome(
            finishes=True, declaration="decision: approve?", reply="From the user (via the showrunner): Approved.")

    def test_separate_relay_with_the_suppliers_name_has_no_verified_origin(self) -> None:
        with director_wait_fixture() as fixture:
            fixture.call(STOP, {"last_assistant_message": "blocked: waiting on the showrunner"}, 1010)
            fixture.call(PROMPT, {"prompt": fixture.message("Merged", address="uds:/relay/socket", name="expected-showrunner")}, 1020)
            self.assertEqual(len(fixture.wait_events()), 1)

    def test_unnamed_supplier_remains_unresolved_and_different_supplier_replaces_wait(self) -> None:
        with director_wait_fixture() as fixture:
            fixture.call(STOP, {"last_assistant_message": "blocked: waiting on a peer review"}, 1010)
            fixture.call(PROMPT, {"prompt": '<cross-session-message from-name="peer">Complete.</cross-session-message>'}, 1020)
            self.assertEqual(len(fixture.wait_events()), 1)
            self.assertEqual(cast(dict[str, object], fixture.wait_events()[0]["expected_supplier"])["state"], "NoNamedSupplier")
            fixture.call(STOP, {"last_assistant_message": "blocked: waiting on claude-one"}, 1030)
            fixture.call(STOP, {"last_assistant_message": "blocked: waiting on claude-two"}, 1040)
            starts = [event for event in fixture.wait_events() if event["event_type"] == "wait_started"]
            self.assertEqual(len(starts), 3)
            self.assertEqual(starts[-1]["expected_supplier"], {"state": "NamedSupplier", "address": "claude-two"})
            self.assertEqual([event["event_type"] for event in fixture.wait_events()].count("wait_unclosed"), 2)

    def test_typed_user_prompt_finishes_the_user_wait_before_conversation_pause(self) -> None:
        with director_wait_fixture(execution="process") as fixture:
            fixture.call(STOP, {"last_assistant_message": "decision: continue?"}, 1010)
            fixture.call(PROMPT, {"prompt": "Continue."}, 1050)
            fixture.call(PROMPT, {"prompt": "Another message."}, 1060)
            waits = fixture.wait_events()
            self.assertEqual([wait["event_type"] for wait in waits], ["wait_started", "wait_finished"])
            self.assertEqual(waits[1]["wait_started_epoch"], 1010)
            self.assertEqual(cast(dict[str, object], waits[1]["wait_end"])["epoch"], 1050)

    def test_only_the_final_line_of_a_director_stop_starts_a_wait(self) -> None:
        with director_wait_fixture() as fixture:
            fixture.call(STOP, {"last_assistant_message": "decision: example\nImplementation complete."}, 1010)
            fixture.call(STOP, {"last_assistant_message": "gate: a subagent result", "agent_id": "worker"}, 1020)
            fixture.call(STOP, {"session_id": "other-session", "last_assistant_message": "gate: unrelated"}, 1030)
            self.assertEqual(fixture.wait_events(), [])
            self.assertFalse((fixture.run / "turn_wait.json").exists())

    def test_probe_hooks_neither_start_nor_finish_a_wait(self) -> None:
        with director_wait_fixture() as fixture:
            fixture.environment["CLAUDE_PROBE_SESSION"] = "1"
            fixture.call(STOP, {"last_assistant_message": "gate: probe"}, 1010)
            self.assertEqual(fixture.wait_events(), [])
            fixture.environment["CLAUDE_PROBE_SESSION"] = "0"
            fixture.call(STOP, {"last_assistant_message": "gate: real wait"}, 1020)
            fixture.environment["CLAUDE_PROBE_SESSION"] = "1"
            fixture.call(PROMPT, {"prompt": '<cross-session-message from-name="peer">Probe.</cross-session-message>'}, 1030)
            self.assertEqual(len(fixture.wait_events()), 1)
            self.assertTrue((fixture.run / "turn_wait.json").exists())

    def test_next_prompt_closes_the_saved_instance_after_the_current_phase_changes(self) -> None:
        with director_wait_fixture() as fixture:
            fixture.call(STOP, {"last_assistant_message": "decision: approve?"}, 1010)
            path = fixture.run / "progress_history_state.json"
            state = cast(dict[str, object], json.loads(path.read_text()))
            state["open_phases"] = [{"id": "7", "instance_id": "new-seven", "status": "active"}]
            _ = path.write_text(json.dumps(state))
            # Even a marker older than active_run's liveness window retains
            # the exact wait to close when the user finally answers.
            for file in fixture.run.iterdir():
                os.utime(file, (1, 1))
            fixture.call(PROMPT, {"prompt": "Approved."}, 1100)
            waits = fixture.wait_events()
            self.assertEqual([wait["phase_instance_id"] for wait in waits], ["original-six", "original-six"])
            self.assertEqual(waits[1]["event_type"], "wait_finished")

    def test_a_subagent_prompt_does_not_finish_the_directors_wait(self) -> None:
        with director_wait_fixture() as fixture:
            fixture.call(STOP, {"last_assistant_message": "decision: user approval"}, 1010)
            fixture.call(PROMPT, {"prompt": "Worker input", "agent_id": "worker"}, 1030)
            self.assertEqual(len(fixture.wait_events()), 1)
            self.assertTrue((fixture.run / "turn_wait.json").exists())


if __name__ == "__main__":
    _ = unittest.main()

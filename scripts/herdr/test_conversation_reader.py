"""Conversation evidence stays distinct from launch evidence."""
from __future__ import annotations

import io
import math
import json
import os
import time
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timezone
from pathlib import Path
from typing import cast, override
from unittest.mock import call, patch


from scripts.herdr import pane_reader, herdr
from scripts.herdr import herdr_types, pane_launch
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib import operation_deadline
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.message import codex_daemon, sessions
from scripts.production import fake_unit_host, staff
from scripts.production.staff_test_support import StaffTestCase, fixture_member, fixture_runtime_id, fixture_worker


class ConversationReaderTests(StaffTestCase):
    """Use private process files for the shared reader."""

    proc: Path = Path()
    identity: str = ""
    launched: str = ""
    places: dict[int, herdr.HerdrPlace] = {}
    reports: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        self.proc = self.root / "reader-proc"
        self.proc.mkdir()
        self.identity = fixture_runtime_id("reader-current")
        self.launched = fixture_runtime_id("reader-launch")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {"HERDR_PROC": str(self.proc), "XDG_CONFIG_HOME": str(self.root / "config")})))
        _ = self.enterContext(patch.object(pane_reader, "_PLATFORM", "linux"))
        _ = self.enterContext(patch.object(sessions, "process_start", return_value="1"))
        _ = self.enterContext(patch.object(sessions, "session_liveness", return_value=sessions.SessionNotLive()))
        _ = self.enterContext(patch.object(codex_daemon, "read_daemons", return_value=[]))
        self.places = {}
        self.reports = {}
        def place(pid: int) -> herdr.HerdrPlace | pane_reader.NotInHerdr:
            return self.places.get(pid, pane_reader.NotInHerdr())

        def pane_row(pane: str) -> pane_reader.PaneIdentity:
            return {"pane_id": pane, "workspace_id": "w1", "session_id": self.reports[pane]}

        _ = self.enterContext(patch.object(pane_reader, "herdr_place_of", side_effect=place))
        _ = self.enterContext(patch.object(pane_reader, "herdr_places", side_effect=lambda: self.places.copy()))
        _ = self.enterContext(patch.object(pane_reader.HerdrReader, "pane_row", side_effect=pane_row))

        def pane_result(*arguments: str, deadline: float = math.inf) -> dict[str, object]:
            del deadline
            pid = int(arguments[-1].removeprefix("pane-"))
            argv = (self.proc / str(pid) / "cmdline").read_bytes().decode().strip("\0").split("\0")
            return {"process_info": {"foreground_processes": [{"pid": pid, "argv": argv}]}}

        _ = self.enterContext(patch.object(pane_reader.HerdrReader, "result", side_effect=pane_result))

        fake_unit_host.process(os.environ, 998060, 1, ["herdr", "server"], {})
        fake_unit_host.process(os.environ, 998061, 998060, ["zsh"], {}, session=998061)
        write_text_atomic(self.proc / "net/unix",
            f"0: 2 0 00010000 0001 01 600 {self.root}/config/herdr/sessions/agents/herdr.sock\n")
        descriptors = self.proc / "998060/fd"
        descriptors.mkdir()
        (descriptors / "3").symlink_to("socket:[600]")

    def codex(self, *, pane: bool = True, arguments: list[str] | None = None,
              environment: dict[str, str] | None = None, pid: int = 998071) -> None:
        argv = arguments or (["codex", "--no-daemon"] if pane else ["codex", "resume", self.launched])
        fake_unit_host.process(os.environ, pid, 998061, argv,
                               environment or {"CODEX_THREAD_ID": self.launched}, session=998061, cwd=self.root)
        write_text_atomic(self.proc / str(pid) / "stat",
            f"{pid} (codex) S 998061 {pid} 998061 1 {pid} " + "0 " * 13 + "1")
        if pane and "app-server" not in argv:
            self.places[pid] = herdr.HerdrPlace("fixture", f"pane-{pid}")
            self.reports[f"pane-{pid}"] = self.identity

    def unreadable_process(self, pid: int) -> None:
        self.codex(pane=False, pid=pid)
        arguments = pane_reader.process_arguments

        def read_arguments(path: Path) -> list[str]:
            if path.name == str(pid):
                raise PermissionError("argv unreadable")
            return arguments(path)

        _ = self.enterContext(patch.object(pane_reader, "process_arguments", side_effect=read_arguments))





    def test_current_identity_requires_current_evidence(self) -> None:
        for evidence in (pane_reader.PaneSessionReport(self.identity), pane_reader.EnvironmentThread(self.identity)):
            with self.subTest(evidence=evidence):
                self.assertEqual(pane_reader.NativeAgentProcess(evidence, "1", {}).current_identity, self.identity)
        launched = pane_reader.NativeAgentProcess(pane_reader.LaunchArgument(self.launched), "1", {})
        self.assertEqual(launched.identity.id, self.launched)
        with self.assertRaisesRegex(ValueError, "launch argument does not prove"):
            _ = launched.current_identity

    def test_codex_pane_report_proves_current_instead_of_a_foreign_open_rollout(self) -> None:
        self.codex()
        foreign = self.root / "rollout-foreign.jsonl"
        _ = foreign.write_text(json.dumps({"type": "session_meta", "payload": {"id": self.launched}}) + "\n")
        descriptors = self.proc / "998071/fd"
        descriptors.mkdir()
        (descriptors / "4").symlink_to(foreign)
        self.assertEqual(herdr.read_conversation(self.identity, "codex"), herdr.LiveConversation("codex", (998071,)))
        self.assertEqual(herdr.read_conversation(self.launched, "codex"), herdr.StoppedConversation())
        observed = pane_reader.native_process(998071, "codex")
        self.assertEqual(observed.identity, pane_reader.PaneSessionReport(self.identity))
        self.assertEqual(observed.environment["CODEX_THREAD_ID"], self.launched)

    def test_codex_resume_argument_is_unknown_outside_a_pane(self) -> None:
        self.codex(pane=False)
        with patch.object(herdr, "_process_display_name", return_value="test-tab"):
            observed = herdr.read_conversation(self.launched, "codex")
        self.assertEqual(observed, herdr.UnknownConversation(
            f"{self.launched} is not proved live or stopped: 1 processes unknown, first: test-tab (Codex thread unknown)",
            shared_codex=True))
        self.assertEqual(pane_reader.native_process(998071, "codex").identity, pane_reader.LaunchArgument(self.launched))

    def test_parallel_sibling_launch_does_not_block_the_stop_proof_of_another_row(self) -> None:
        unit = fixture_member("unit", name="unit", parent=fixture_member("showrunner", name="showrunner").id)
        backend = staff.CodexBackend(self.root / "codex")
        stopping = fixture_worker("stopping", unit.id, backend=backend)
        sibling = fixture_worker("sibling", unit.id, backend=backend)
        # The pane shell is still the foreground owner, so only the resume argument names the launch.
        self.codex(pane=False, arguments=["codex", "resume", str(sibling.current_session)],
                   environment={"CODEX_THREAD_ID": str(sibling.current_session)})
        fake_unit_host.process(os.environ, 998072, 998061, ["zsh"], {}, session=998061)
        self.places[998071] = herdr.HerdrPlace("fixture", "pane-998072")

        def record(owner: staff.StaffRow) -> None:
            entry: pane_launch.CurrentLaunch = {"staff_id": owner.id, "session_id": owner.current_session,
                "pane_id": "pane-998072", "kind": "codex", "cwd": str(self.root), "name": owner.name,
                "model": "", "remote_control": False, "environment": {}, "flags_read": True,
                "written_at": datetime.now(timezone.utc).isoformat()}
            pane_launch.write(pane_launch.record_directory() / "fixture.json", entry)

        target = str(stopping.current_session)
        with patch.object(herdr, "_process_display_name", return_value="test-tab"):
            unrecorded = herdr.read_conversation(target, "codex")
            record(sibling)
            recorded = herdr.read_conversation(target, "codex")
            sibling_read = herdr.read_conversation(str(sibling.current_session), "codex")
            record(stopping)
            own_pane = herdr.read_conversation(target, "codex")
        unknown = herdr.UnknownConversation(
            f"{target} is not proved live or stopped: 1 processes unknown, first: test-tab (Codex thread unknown)",
            shared_codex=True)
        self.assertEqual(unrecorded, unknown)
        self.assertEqual(recorded, herdr.StoppedConversation())
        self.assertIsInstance(sibling_read, herdr.UnknownConversation)
        self.assertEqual(own_pane, unknown)

    def test_live_identity_does_not_name_an_unknown_process_elsewhere(self) -> None:
        self.codex()
        self.unreadable_process(998072)
        with patch.object(herdr, "_process_display_name") as name:
            self.assertEqual(herdr.read_conversation(self.identity, "codex"),
                             herdr.LiveConversation("codex", (998071,)))
        name.assert_not_called()

    def test_missing_identity_keeps_the_unknown_process_reason(self) -> None:
        self.codex()
        self.unreadable_process(998072)
        with patch.object(herdr, "_process_display_name", return_value="test-tab") as name:
            observed = herdr.read_conversation("absent", "codex")
        name.assert_called_once_with(998072)
        self.assertEqual(observed, herdr.UnknownConversation(
            "absent is not proved live or stopped: 1 processes unknown, first: test-tab (process argv unknown)",
            shared_codex=True))

    def test_shared_snapshot_names_unknown_processes_in_note_order(self) -> None:
        self.codex(pane=False, pid=998071)
        self.unreadable_process(998072)
        home = self.root / "account"
        read = codex_daemon.DaemonRead(codex_daemon.CodexDaemon(home, home / "socket"),
                                     codex_daemon.DaemonUnreadable("control socket unavailable"))

        def display_name(pid: int) -> str:
            return f"test-tab-{pid}"

        with (patch.object(codex_daemon, "read_daemons", return_value=[read]),
              patch.object(herdr, "_process_display_name", side_effect=display_name) as name):
            snapshot = herdr.codex_conversations()
        self.assertEqual(snapshot.unknown, (
            "test-tab-998072 (process argv unknown)",
            f"{home} (Codex daemon unknown: control socket unavailable)",
            "test-tab-998071 (Codex thread unknown)"))
        self.assertEqual(name.call_args_list, [call(998072), call(998071)])

    def test_daemon_clients_use_one_read_and_prove_every_loaded_thread(self) -> None:
        home = self.root / "account"
        for pid in (998071, 998072):
            self.codex(pane=False, arguments=["codex"], environment={"CODEX_HOME": str(home)}, pid=pid)
        read = codex_daemon.DaemonRead(codex_daemon.CodexDaemon(home, home / "socket"), [
            codex_daemon.DaemonSession(identity, str(self.root), "idle")
            for identity in (self.identity, self.launched)])
        with patch.object(codex_daemon, "read_daemons", return_value=[read]) as reader:
            snapshot = herdr.codex_conversations()
        reader.assert_called_once_with(os.environ)
        self.assertEqual(snapshot, herdr.CodexConversations({self.identity: (), self.launched: ()}, ()))
        self.assertEqual(herdr.read_conversation(self.identity, "codex", codex=snapshot), herdr.LiveConversation("codex", ()))
        self.assertEqual(herdr.read_conversation("absent", "codex", codex=snapshot), herdr.StoppedConversation())

    def test_unreadable_daemon_names_the_account_once_for_multiple_clients(self) -> None:
        home = self.root / "account"
        for pid in (998071, 998072):
            self.codex(pane=False, arguments=["codex"], environment={"CODEX_HOME": str(home)}, pid=pid)
        read = codex_daemon.DaemonRead(codex_daemon.CodexDaemon(home, home / "socket"),
                                     codex_daemon.DaemonUnreadable("control socket unavailable"))
        with (patch.object(codex_daemon, "read_daemons", return_value=[read]),
              patch.object(herdr, "_process_display_name") as name):
            snapshot = herdr.codex_conversations()
        name.assert_not_called()
        self.assertEqual(snapshot.unknown, (f"{home} (Codex daemon unknown: control socket unavailable)",))
        observed = herdr.read_conversation(self.identity, "codex", codex=snapshot)
        self.assertIsInstance(observed, herdr.UnknownConversation)
        assert isinstance(observed, herdr.UnknownConversation)
        self.assertTrue(observed.shared_codex)
        self.assertIn(str(home), observed.reason)

    def test_readable_empty_daemon_resolves_a_client_without_an_open_rollout(self) -> None:
        home = self.root / "account"
        self.codex(pane=False, arguments=["codex"], environment={"CODEX_HOME": str(home)})
        read = codex_daemon.DaemonRead(codex_daemon.CodexDaemon(home, home / "socket"), [])
        with patch.object(codex_daemon, "read_daemons", return_value=[read]):
            self.assertEqual(herdr.read_conversation(self.identity, "codex"), herdr.StoppedConversation())

    def test_readable_daemon_does_not_resolve_a_client_with_daemon_disabled(self) -> None:
        home = self.root / "account"
        self.codex(pane=False, arguments=["codex", "--no-daemon"], environment={"CODEX_HOME": str(home)})
        read = codex_daemon.DaemonRead(codex_daemon.CodexDaemon(home, home / "socket"), [])
        with (patch.object(codex_daemon, "read_daemons", return_value=[read]),
              patch.object(herdr, "_process_display_name", return_value="test-client")):
            self.assertEqual(herdr.codex_conversations().unknown, ("test-client (Codex thread unknown)",))

    def test_pid_update_loop_helper_needs_no_conversation_read(self) -> None:
        self.codex(pane=False, arguments=["codex", "-c", "key=value", "app-server", "daemon", "pid-update-loop"])
        with patch.object(pane_reader, "native_process") as native:
            self.assertEqual(herdr.codex_conversations(), herdr.CodexConversations({}, ()))
        native.assert_not_called()

    def test_idle_app_server_without_a_run_remains_unknown(self) -> None:
        self.codex(pane=False, arguments=["codex", "app-server"])
        with patch.object(herdr, "_process_display_name", return_value="test-server"):
            snapshot = herdr.codex_conversations()
        self.assertEqual(snapshot.unknown, ("test-server (Codex thread unknown)",))

    def test_row_specific_claude_failure_is_not_shared_codex_uncertainty(self) -> None:
        snapshot = herdr.CodexConversations({}, ("test-server unknown",))
        with patch.object(sessions, "session_liveness", return_value=sessions.SessionLivenessUnknown("record unavailable")):
            observed = herdr.read_conversation(self.identity, codex=snapshot)
        self.assertIsInstance(observed, herdr.UnknownConversation)
        assert isinstance(observed, herdr.UnknownConversation)
        self.assertFalse(observed.shared_codex)

    def test_supplied_snapshot_matches_fresh_live_unknown_and_stopped_reads(self) -> None:
        self.codex()
        for evidence in (pane_reader.PaneSessionReport(self.identity), pane_reader.LaunchArgument(self.launched),
                         pane_reader.PaneSessionReport("other-thread")):
            with (self.subTest(evidence=evidence),
                  patch.object(pane_reader, "native_process", return_value=pane_reader.NativeAgentProcess(evidence, "1", {})),
                  patch.object(herdr, "_process_display_name", return_value="test-tab")):
                fresh = herdr.read_conversation(self.identity, "codex")
                snapshot = herdr.codex_conversations()
                with patch.object(herdr, "codex_conversations") as scan:
                    self.assertEqual(herdr.read_conversation(self.identity, "codex", codex=snapshot), fresh)
                    self.assertEqual(herdr.read_conversation(self.identity, codex=snapshot), fresh)
                scan.assert_not_called()
                if isinstance(evidence, pane_reader.LaunchArgument):
                    self.assertIsInstance(fresh, herdr.UnknownConversation)
                elif evidence.id == self.identity:
                    self.assertEqual(fresh, herdr.LiveConversation("codex", (998071,)))
                else:
                    self.assertEqual(fresh, herdr.StoppedConversation())

    def test_a_group_of_reads_shares_one_process_scan(self) -> None:
        self.codex()
        evidence = pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(self.identity), "1", {})
        with (patch.object(pane_reader, "native_process", return_value=evidence),
              patch.object(pane_reader, "codex_process_scan", wraps=pane_reader.codex_process_scan) as scan):
            with herdr.share_codex_scan():
                for _ in range(2):
                    self.assertEqual(herdr.read_conversation(self.identity, "codex"), herdr.LiveConversation("codex", (998071,)))
            scan.assert_called_once()
            _ = herdr.read_conversation(self.identity, "codex")
        self.assertEqual(scan.call_count, 2)

    def test_claude_read_ignores_codex_snapshot_and_never_scans(self) -> None:
        with (patch.object(herdr, "codex_conversations") as scan,
              patch.object(sessions, "session_liveness", return_value=sessions.LiveSessionProcess(998071))):
            snapshot = herdr.CodexConversations({self.identity: (998072,)}, ("test-tab (Codex thread unknown)",))
            self.assertEqual(herdr.read_conversation(self.identity, "claude", codex=snapshot), herdr.LiveConversation("claude", (998071,)))
            self.assertEqual(herdr.read_conversation(self.identity, "claude"), herdr.LiveConversation("claude", (998071,)))
        scan.assert_not_called()

    def test_running_threads_uses_a_supplied_snapshot_and_reports_each_unknown_once(self) -> None:
        snapshot = herdr.CodexConversations({self.identity: ()}, ("test-tab unknown", "test-tab unknown"))
        with (patch.object(herdr, "codex_conversations") as scan,
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(herdr.running_codex_threads(thread_host=lambda _argv: False, codex=snapshot), {self.identity})
        scan.assert_not_called()
        self.assertEqual(errors.getvalue(), "anomaly: test-tab unknown; not blocking\n")


    def test_daemon_snapshot_read_runs_inside_the_operation_deadline(self) -> None:
        observed_deadlines: list[float] = []

        def read(_environment: object) -> list[codex_daemon.DaemonRead]:
            observed_deadlines.append(time.monotonic() + operation_deadline.remaining())
            return []

        with (operation_deadline.within(deadline := time.monotonic() + 0.5),
              patch.object(codex_daemon, "read_daemons", side_effect=read)):
            _ = herdr.codex_conversations()
        self.assertEqual(len(observed_deadlines), 1)
        self.assertAlmostEqual(observed_deadlines[0], deadline, places=3)

    def test_unknown_other_process_names_the_target_first(self) -> None:
        unknown = ["morty (Codex thread unknown)\nprivate detail", "other (Codex thread unknown)", "pid 42 (Codex thread unknown)"]
        with patch.object(herdr, "codex_conversations", return_value=herdr.CodexConversations({}, tuple(unknown))):
            observed = herdr.read_conversation(self.identity, "codex")
        self.assertIsInstance(observed, herdr.UnknownConversation)
        assert isinstance(observed, herdr.UnknownConversation)
        self.assertEqual(observed.reason, f"{self.identity} is not proved live or stopped: "
                         + "3 processes unknown, first: morty (Codex thread unknown) private detail")
        self.assertEqual(len(observed.reason.splitlines()), 1)
        with redirect_stderr(io.StringIO()) as output:
            herdr.conversation_note(observed)
        self.assertEqual(output.getvalue().count(self.identity), 1)

    def test_complete_read_proves_stopped_for_both_runtimes(self) -> None:
        for kind in ("claude", "codex", ""):
            with self.subTest(kind=kind):
                self.assertEqual(herdr.read_conversation(self.identity, kind), herdr.StoppedConversation())

    def test_claude_registry_proves_the_live_target(self) -> None:
        with patch.object(sessions, "session_liveness", return_value=sessions.LiveSessionProcess(998071)):
            self.assertEqual(herdr.read_conversation(self.identity, "claude"), herdr.LiveConversation("claude", (998071,)))
            self.assertEqual(herdr.read_conversation(self.identity), herdr.LiveConversation("claude", (998071,)))

    def test_unknown_claude_record_never_proves_stopped(self) -> None:
        with (patch.object(sessions, "session_liveness", return_value=sessions.SessionLivenessUnknown(
                  str(self.root / "998071.json") + ": unreadable record")),
              patch.object(herdr, "_process_display_name", return_value="test-tab")):
            observed = herdr.read_conversation(self.identity, "claude")
        self.assertIsInstance(observed, herdr.UnknownConversation)
        assert isinstance(observed, herdr.UnknownConversation)
        self.assertIn("test-tab", observed.reason)
        self.assertIn("unreadable record", observed.reason)

    def test_known_codex_live_target_survives_an_unknown_claude_record(self) -> None:
        self.codex()
        with patch.object(sessions, "session_liveness", return_value=sessions.SessionLivenessUnknown("private record unavailable")):
            self.assertEqual(herdr.read_conversation(self.identity), herdr.LiveConversation("codex", (998071,)))

    def test_managed_daemon_rollout_alone_does_not_prove_live(self) -> None:
        self.codex(arguments=["codex", "app-server", "--managed-daemon"])
        self.assertEqual(herdr.read_conversation(self.identity, "codex"), herdr.StoppedConversation())

    def test_tab_name_read_failure_uses_registry_then_pid_for_both_runtimes(self) -> None:
        self.codex(pane=False)
        record: sessions.SessionRecord = {"pid": 998071, "sessionId": self.launched, "name": "test-session",
            "messagingSocketPath": "", "updatedAt": 1, "tmux": "", "formerNames": []}
        for kind in ("claude", "codex"):
            for registry_fails in (False, True):
                with (self.subTest(kind=kind, registry_fails=registry_fails),
                      patch.object(pane_reader, "herdr_place_of", return_value=herdr.HerdrPlace("agents", "w1:p1")),
                      patch.object(herdr.Herdr, "pane_tab", side_effect=herdr_types.HerdrFailure("tab read failed")),
                      patch.object(sessions, "running_sessions", return_value=[record],
                          side_effect=OSError("registry read failed") if registry_fails else None),
                      patch.object(sessions, "session_liveness", return_value=sessions.SessionLivenessUnknown("998071.json: unreadable")),
                      redirect_stderr(io.StringIO()) as output):
                    observed = herdr.read_conversation(self.launched, kind)
                    self.assertIsInstance(observed, herdr.UnknownConversation)
                    assert isinstance(observed, herdr.UnknownConversation)
                    herdr.conversation_note(observed)
                expected = "pid 998071" if registry_fails else "test-session"
                self.assertIn(expected, output.getvalue())
                self.assertEqual(len(output.getvalue().splitlines()), 1)


class LoadedThreadsTests(unittest.TestCase):
    def test_native_clients_are_read_with_all_pages(self) -> None:
        from scripts.agents.codex_test_support import StubAppServer

        def respond(request: dict[str, object]) -> list[dict[str, object]]:
            params = request.get("params", {})
            result: dict[str, object] = {}
            if request.get("method") == "thread/loaded/list":
                result = ({"data": ["second"]} if params else {"data": ["first"], "nextCursor": "page2"})
            return [{"id": request["id"], "result": result}]

        for response in (respond, respond):
            server = StubAppServer(response)
            self.addCleanup(server.close)
            deadline = time.monotonic() + TEST_HANG_GUARD_SECS
            client = herdr.LoadedThreadRpc(server.port, deadline)
            self.addCleanup(client.connection.close)
            self.assertEqual(herdr.loaded_threads(client, deadline), {"first", "second"})
            self.assertEqual([request["params"] for request in server.requests
                              if request["method"] == "thread/loaded/list"], [{}, {"cursor": "page2"}])

    def test_a_failed_page_gives_no_partial_result_and_expiry_prevents_a_request(self) -> None:
        from scripts.agents.codex_test_support import StubAppServer

        def respond(request: dict[str, object]) -> list[dict[str, object]]:
            if request.get("method") == "thread/loaded/list":
                return [{"id": request["id"], "error": {"message": "probe failed"}}]
            return [{"id": request["id"], "result": {}}]

        server = StubAppServer(respond)
        self.addCleanup(server.close)
        deadline = time.monotonic() + TEST_HANG_GUARD_SECS
        client = herdr.LoadedThreadRpc(server.port, deadline)
        self.addCleanup(client.connection.close)
        with self.assertRaisesRegex(ValueError, "probe failed"):
            _ = herdr.loaded_threads(client, deadline)
        requests = list(server.requests)
        with self.assertRaisesRegex(ValueError, "timed out"):
            _ = herdr.loaded_threads(client, time.monotonic())
        self.assertEqual(server.requests, requests)

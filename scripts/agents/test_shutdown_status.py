"""Regression tests for shutdown status rendering and account resolution."""

from __future__ import annotations

import sys
from pathlib import Path


from scripts.whoami.note_file import note_name

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread, current_thread
from typing import cast, final, override
from collections.abc import Generator
from unittest.mock import patch

from scripts.agents.test_support import ShutdownSendLeaf, ShutdownTestCase
from scripts.production.staff_test_support import fixture_member, fixture_worker
from scripts.agents import shutdown, restart, shutdown_record, stop_resume, inventory, remote, status_entry
from scripts.mac_test.mac_ssh_test_support import real_exit_codes
from scripts.accounts import role_map
from scripts.lib.groups_file_test_support import fixture_groups_file
from scripts.herdr import herdr, worker_panes
from scripts.production import staff, session_staff
from scripts.whoami.account import Account, UnreadableAccount
from scripts.whoami import agent_accounts
from scripts.herdr import pane_reader
from scripts.agents.inventory import Inventory
from scripts.agents.stop_results import ClaudeStartState


LOGIN = "owner@example.com"


def action_line(label: str, verb: str, names: str, machine: str = "natedev") -> str:
    identities = ",".join(name + "-id" for name in names.split(", "))
    return (f"  {label}: in a terminal on {machine}: ~/.claude/scripts/lib/py "
        f"~/.claude/scripts/agents/shutdown.py {verb} {LOGIN} --here --only {identities} · {names}")


def empty_inventory(machine: str = "natedev") -> Inventory:
    return {
        "machine": machine,
        "login": LOGIN,
        "label": "claude2",
        "sessions": [],
        "unattributed": [],
    }


def empty_recovery_inventory() -> inventory.Inventory:
    return empty_inventory()


def complete_session(*, host: object) -> dict[str, object]:
    return {
        "session_id": "11111111-1111-1111-1111-111111111111",
        "config_dir": str(Path.home() / ".claude2"),
        "pid": 1234,
        "proc_start": "process-start",
        "name": "shutdown",
        "cwd": "/tmp/checkout",
        "kind": "top-level",
        "probe": False,
        "status": "idle",
        "updated_at": 0,
        "host": host,
        "model": {"kind": "model", "name": "opus"},
        "checkout": {
            "kind": "git",
            "path": "/tmp/checkout",
            "head": {"kind": "branch", "name": "main"},
            "upstream": {"kind": "tracking", "ahead": 0},
            "dirty": [],
        },
        "run_dirs": [],
        "timers": [],
    }


def setUpModule() -> None:
    """The times these tests expect are Pacific; the user's zone setting must not change them."""
    unittest.enterModuleContext(patch.dict(os.environ, {"USER_ZONE": "America/Los_Angeles"}))


@final
class ShutdownStatusTests(ShutdownTestCase):
    def test_readiness_names_a_running_worker_and_waits_until_its_turn_ends(self) -> None:
        parent = fixture_member("unit", name="readiness-unit",
                                parent=fixture_member("showrunner", name="readiness-owner").id)
        row = fixture_worker("test-worker", parent.id)
        record = staff.local_snapshot()
        busy = worker_panes.OpenWorker(row, "w1:p1", "agents", herdr.AgentStatus.WORKING)
        idle = worker_panes.OpenWorker(row, "w1:p1", "agents", herdr.AgentStatus.IDLE)
        with (patch.object(session_staff, "pane_parents", return_value=[parent]),
              patch.object(worker_panes, "observe_parents", side_effect=[{parent.id: [busy]}, {parent.id: [idle]}]),
              patch("scripts.agents.shutdown.time.sleep") as delay,
              redirect_stdout(io.StringIO()) as output):
            shutdown.wait_for_workers(record)
        delay.assert_called_once_with(1)
        self.assertEqual(output.getvalue().splitlines(),
                         [f"{row.name}: {row.current_session}: waiting for worker turn"])

    def test_stop_reports_each_unresolved_worker_and_the_director_result(self) -> None:
        parent = staff.StaffRow(staff.StaffId("director"), "unit", "director", staff.STAFF_ROOT,
                                current_session=staff.StaffId("director-session"), unit_type=staff.UnitDetails("direct"))
        row = staff.StaffRow(staff.StaffId("worker"), "worker", "impl", staff.ReportsTo(parent.id),
                             current_session=staff.StaffId("worker-session"))
        record = staff.StaffSnapshot((parent, row))
        def observe(_parent: staff.StaffId, _record: staff.StaffSnapshot) -> list[worker_panes.WorkerPane]:
            print("anomaly: impl: terminal changed", file=sys.stderr)
            return [worker_panes.UncertainWorker(row, "terminal changed")]
        for result, expected in ((stop_resume.StopFailed("director-session", "director stop failed"), "director stop failed"),
                                 (stop_resume.NotRunning("director-session"), "unchanged")):
            with (self.subTest(result=result), patch.object(staff, "initial_snapshot", return_value=record),
                  patch.object(worker_panes, "worker_run", return_value=self.root / "run"),
                  patch.object(worker_panes, "observe", side_effect=observe),
                  patch.object(stop_resume, "stop", return_value=result),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(shutdown.main(["stop", "director"]), 1)
            text = output.getvalue() + errors.getvalue()
            self.assertEqual(text.count("anomaly: impl: terminal changed"), 1, text)
            self.assertIn(expected, text)

    def test_live_record_pruning_precedes_worker_window(self) -> None:
        row = fixture_member("producer", name="held-live")
        record = staff.StaffSnapshot((row,))
        shutdown_record.save([str(row.id), "down-row"])

        def window(selected: staff.StaffSnapshot) -> None:
            self.assertIs(selected, record)
            self.assertEqual(shutdown_record.read(), ["down-row"])

        with (patch.object(staff, "initial_snapshot", return_value=record),
              patch.object(restart, "live_rows", return_value=restart.CompleteLiveRows([row])),
              patch.object(herdr, "read_conversation", return_value=herdr.LiveConversation("claude", (123,))),
              patch.object(shutdown, "wait_for_workers", side_effect=window)):
            self.assertEqual(shutdown.main(["held-sessions"]), 0)

    def test_scoped_held_sessions_merges_selected_rows(self) -> None:
        first = fixture_member("producer", name="first")
        other = fixture_member("producer", name="other")
        record = staff.StaffSnapshot((first, other))
        shutdown_record.save([str(other.id), "earlier"])
        with (patch.object(staff, "initial_snapshot", return_value=record),
              patch.object(restart, "live_rows", return_value=restart.CompleteLiveRows([first])) as live,
              patch.object(shutdown, "wait_for_workers")):
            self.assertEqual(shutdown.main(["held-sessions", "--only", str(first.id)]), 0)
        self.assertEqual(shutdown_record.read(), [str(other.id), "earlier", str(first.id)])
        self.assertEqual(live.call_args.kwargs["selection"], restart.SelectedRestartRows(frozenset({first.id})))

    def test_direct_resume_removes_only_the_confirmed_live_row(self) -> None:
        row = fixture_member("producer", name="resume-target")
        for reference in (row.name, str(row.id), str(row.current_session)):
            for state in (ClaudeStartState.STARTED, ClaudeStartState.ALREADY_RUNNING):
                with self.subTest(reference=reference, state=state):
                    shutdown_record.save(["earlier", str(row.id)])
                    result = stop_resume.ClaudeUp(row.current_session, "w1:p1", "claude2", start_state=state)
                    with patch.object(stop_resume, "_resume_once", return_value=result):
                        self.assertEqual(stop_resume.resume(reference), result)
                    self.assertEqual(shutdown_record.read(), ["earlier"])
        shutdown_record.save(["earlier", str(row.id)])
        failed = stop_resume.ResumeFailed(row.current_session, "fixture failure")
        with patch.object(stop_resume, "_resume_once", return_value=failed):
            self.assertEqual(stop_resume.resume(str(row.id)), failed)
        self.assertEqual(shutdown_record.read(), ["earlier", str(row.id)])

    def test_named_resume_cleanup_precedes_a_stop_after_the_row_lock_releases(self) -> None:
        row = fixture_member("producer", name="resume-race",
                             worktree=staff.PresentWorktree(remote.local_machine(), self.root / "producer"))
        shutdown_record.save([str(row.id)])
        operation = staff.row_operation
        stopped_again: list[str] = []
        depth = 0

        @contextmanager
        def lock(reference: str) -> Generator[None]:
            nonlocal depth
            depth += 1
            with operation(reference):
                yield
            depth -= 1
            if depth == 0 and not stopped_again:
                stopped_again.append(reference)
                with operation(reference):
                    shutdown_record.update(started=[], pending=[reference])

        with (patch.object(stop_resume, "_resume_once", return_value=
                           stop_resume.ClaudeUp(row.current_session, "w1:p1", "claude2")),
              patch.object(staff, "row_operation", side_effect=lock)):
            self.assertEqual(shutdown.main(["resume", str(row.id)]), 0)
        self.assertEqual(stopped_again, [str(row.id)])
        self.assertEqual(shutdown_record.read(), [str(row.id)])

    def test_paused_resume_removes_the_row_only_after_a_delivered_continuation(self) -> None:
        from scripts.whoami import quota_state

        owner = fixture_member("showrunner", name="resume-owner")
        row = fixture_member("unit", name="resume-unit", parent=owner.id,
                             worktree=staff.PresentWorktree(remote.local_machine(), self.root / "unit"))
        notice = "Codex workers have no capacity. Send no assign."
        for delivered, held in ((True, False), (False, False), (True, True)):
            with self.subTest(delivered=delivered, held=held):
                _ = staff.pause(str(row.id), "maintenance")
                shutdown_record.save(["earlier", str(row.id)])
                outcome = {"kind": "sent"} if delivered else {"kind": "unconfirmed", "reason": "fixture failure"}
                with (patch.object(stop_resume, "running_on_account",
                                   return_value=stop_resume.ClaudeUp(row.current_session, "w1:p1", "claude2")),
                      patch.object(quota_state, "no_worker_mode", return_value=held),
                      patch.object(quota_state, "no_worker_notice", return_value=notice),
                      patch.object(shutdown, "_message", return_value=outcome) as message):
                    self.assertEqual(shutdown.main(["resume", str(row.id)]), 0 if delivered else 1)
                self.assertEqual(shutdown_record.read(), ["earlier"] if delivered else ["earlier", str(row.id)])
                self.assertEqual(message.call_args.args[1], f"Continue where you stopped. {notice}" if held else
                                 "Continue where you stopped. Resume your existing workers. Do not open new workers.")


    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root = Path()
        self.notes = Path()
        self.state = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        _ = self.enterContext(real_exit_codes())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.notes = self.root / "agents"
        self.notes.mkdir()
        self.state = self.root / "shutdown-state"
        self.state.mkdir()
        binary_root = self.root / "bin"
        binary_root.mkdir()
        ssh = binary_root / "ssh"
        _ = ssh.write_text(
            f"""#!{sys.executable}
import os
import sys

command = sys.argv[-1]
if " records --json --here" in command:
    if os.environ.get("SHUTDOWN_STATUS_RECORD_TRANSPORT") == "255":
        raise SystemExit(255)
    print(os.environ.get("SHUTDOWN_STATUS_RECORD_OUTPUT", "[]"))
    print("rc=" + os.environ.get("SHUTDOWN_STATUS_RECORD_RC", "0"))
elif " conductor-status " in command:
    print(os.environ.get("SHUTDOWN_CONDUCTOR_OUTPUT", '{{"kind": "not running"}}'))
    print("rc=0")
else:
    print(os.environ["SHUTDOWN_STATUS_INVENTORY_OUTPUT"])
    print("rc=0")
""",
            encoding="utf-8",
        )
        ssh.chmod(0o755)
        environment = {
            **os.environ,
            "HOME": str(self.root),
            "AGENT_NOTES_DIR": str(self.notes),
            "PATH": str(binary_root) + os.pathsep + os.environ.get("PATH", ""),
            "SHUTDOWN_STATE_DIR": str(self.state),
            "SHUTDOWN_STATUS_INVENTORY_OUTPUT": json.dumps(
                empty_inventory(machine="Mac")
            ),
        }
        environment_context: object = cast(
            object,
            self.enterContext(patch.dict(os.environ, environment, clear=True)),
        )
        del environment_context

    def write_note(self, label: str, login: str) -> None:
        _ = (self.notes / note_name(label)).write_text(
            f"---\nlogin: {login}\nsessions: 1\n---\n",
            encoding="utf-8",
        )


    def run_status(
        self, status: int, output: str, *, as_json: bool = True
    ) -> tuple[int, str, str]:
        standard_output = io.StringIO()
        standard_error = io.StringIO()
        arguments = ["status", LOGIN]
        if as_json:
            arguments.append("--json")
        with (
            patch.object(status_entry, "inventory", return_value=empty_inventory()),
            patch.object(remote, "run_remote", return_value=(status, output)),
            patch.object(remote, "other_machine", return_value="Mac"),
            redirect_stdout(standard_output),
            redirect_stderr(standard_error),
        ):
            result = shutdown.main(arguments)
        return result, standard_output.getvalue(), standard_error.getvalue()

    def run_plain_status_with_ssh(self) -> tuple[int, str, str]:
        self.allow_leaf(ShutdownSendLeaf.RUN_REMOTE)
        standard_output = io.StringIO()
        standard_error = io.StringIO()
        with (
            patch.object(status_entry, "inventory", return_value=empty_inventory()),
            patch.object(remote, "other_machine", return_value="Mac"),
            redirect_stdout(standard_output),
            redirect_stderr(standard_error),
        ):
            result = shutdown.main(["status", LOGIN])
        return result, standard_output.getvalue(), standard_error.getvalue()

    def test_empty_inventory_renders_no_sessions_for_the_account(self) -> None:
        standard_output = io.StringIO()
        with (
            patch.object(status_entry, "inventory", return_value=empty_inventory()),
            redirect_stdout(standard_output),
        ):
            result = shutdown.main(["status", LOGIN, "--here"])

        self.assertEqual(result, 0)
        self.assertIn("natedev:\n  no sessions on claude2\n", standard_output.getvalue())

    def test_status_shows_the_recorded_test_kind(self) -> None:
        session = complete_session(host={"kind": "terminal"})
        session.update(kind="test_producer", name="fixture-test-producer")
        report = inventory.parse_inventory(json.dumps({**empty_inventory(), "sessions": [session]}))
        with (patch.object(status_entry, "inventory", return_value=report),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(shutdown.main(["status", LOGIN, "--here"]), 0)
        self.assertIn("\n  test_producer fixture-test-producer ", output.getvalue())
        self.assertNotIn("\n  producer fixture-test-producer ", output.getvalue())

    def test_peer_status_omits_the_test_route(self) -> None:
        route = role_map.RoleMap({}, "codex1", test=role_map.TestAccounts("claude2", "codex3"))
        payload = status_entry.PeerStatusAuthority(staff.StaffSnapshot(()), route).encode()
        self.assertNotIn('"test"', payload)
        self.assertIn('"test"', role_map.encode_role_map(route))
        received = status_entry.decode_peer_status_authority(payload)
        assert isinstance(received, status_entry.PeerStatusAuthority)
        self.assertEqual(received.accounts.workers, "codex1")

    def test_status_preserves_live_routes_without_a_test_key(self) -> None:
        groups = fixture_groups_file(self.root)
        groups.parent.mkdir(parents=True)
        _ = groups.write_text('{"units":"claude2"}\n')
        _ = groups.with_name("accounts.json").write_text('{"workers":"codex1"}\n')
        session = complete_session(host={"kind": "terminal"})
        session.update(kind="unit", name="live-director")
        local = inventory.parse_inventory(json.dumps({**empty_inventory(), "sessions": [session]}))
        peer = empty_inventory("Mac")

        def read_local(login: str) -> Inventory:
            self.assertEqual(login, LOGIN)
            self.assertEqual(role_map.read_role_map(), role_map.RoleMap({"units": "claude2"}, "codex1"))
            return local

        def read_peer(arguments: list[str], *, stdin: str,
                      cancellation: remote.RemoteCallCancellation | None = None) -> tuple[int, str]:
            del cancellation
            self.assertEqual(arguments, ["status", LOGIN, "--json", "--here"])
            payload = cast(dict[str, str], json.loads(stdin))
            self.assertEqual(cast(object, json.loads(payload["role_map"])),
                             {"groups": {"units": "claude2"}, "workers": "codex1"})
            return 0, json.dumps(peer)

        with (patch.object(staff, "provides_peer_authority", return_value=True),
              patch.object(status_entry, "inventory", side_effect=read_local),
              patch.object(remote, "run_remote", side_effect=read_peer),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(shutdown.main(["status", LOGIN, "--json"]), 0)
        self.assertEqual(cast(object, json.loads(output.getvalue())), [local, peer])

    def test_status_names_the_workers_kept_by_the_director_pause(self) -> None:
        owner = fixture_member("showrunner", name="production")
        director = fixture_member("unit", name="selected", parent=owner.id)
        other = fixture_member("unit", name="other", parent=owner.id)
        review = fixture_worker("review", director.id)
        impl = fixture_worker("impl", director.id)
        stopped = fixture_worker("stopped", director.id)
        closed = fixture_worker("closed", director.id)
        _ = fixture_worker("unrelated", other.id)
        _ = staff.pause(str(director.id), "maintenance", keep_workers=True)
        _ = staff.pause(str(other.id), "maintenance")
        reports = [
            {**complete_session(host={"kind": "unknown"}), "kind": "unit", "name": row.name,
             "session_id": row.current_session}
            for row in (director, other)
        ]
        report = inventory.parse_inventory(json.dumps({**empty_inventory(), "sessions": reports}))
        states = {director.id: [worker_panes.OpenWorker(review, "w1:p1", "review", herdr.AgentStatus.IDLE),
                                worker_panes.OpenWorker(impl, "w1:p2", "impl", herdr.AgentStatus.WORKING),
                                worker_panes.StoppedWorker(stopped, "w1:p3", "stopped"),
                                worker_panes.ClosedWorker(closed)]}
        with (patch.object(status_entry, "inventory", return_value=report),
              patch.object(worker_panes, "observe_parents", return_value=states),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(shutdown.main(["status", LOGIN, "--here"]), 0)
        lines = output.getvalue().splitlines()
        self.assertTrue(any("unit selected" in line and "paused (workers kept: impl, review)" in line for line in lines))
        self.assertFalse(any("unit other" in line and "workers kept" in line for line in lines))

        with (patch.object(status_entry, "inventory", return_value=report),
              patch.object(worker_panes, "observe_parents", return_value=states),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(shutdown.main(["status", LOGIN, "--here", "--json"]), 0)
        expected = {**report, "sessions": [{**report["sessions"][0], "kept_workers": ["impl", "review"]},
                                           report["sessions"][1]]}
        self.assertEqual(output.getvalue(), json.dumps(expected, sort_keys=True) + "\n")

        peer = {**expected, "machine": "Mac"}
        result, peer_output, errors = self.run_status(0, json.dumps(peer))
        self.assertEqual((result, errors), (0, ""))
        self.assertEqual(json.loads(peer_output), [empty_inventory(), peer])

    def test_peer_status_keeps_the_local_workers_for_a_shared_session_id(self) -> None:
        session = complete_session(host={"kind": "unknown"})
        local = inventory.parse_inventory(json.dumps({**empty_inventory(), "sessions": [session]}))
        peer: dict[str, object] = {**empty_inventory("Mac"), "sessions": [{**session, "kept_workers": []}]}
        identity = str(session["session_id"])
        with (patch.object(status_entry, "_local_inventory", return_value=(local, {identity: ["impl"]})),
              patch.object(remote, "run_remote", return_value=(0, json.dumps(peer))),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(shutdown.main(["status", LOGIN, "--json"]), 0)
            with redirect_stdout(io.StringIO()) as human:
                self.assertEqual(shutdown.main(["status", LOGIN]), 0)
        reports = cast(list[dict[str, object]], json.loads(output.getvalue()))
        self.assertEqual(reports, [
            {**local, "sessions": [{**session, "kept_workers": ["impl"]}]}, peer,
        ])
        lines = [line for line in human.getvalue().splitlines() if "workers kept" in line]
        self.assertEqual([line.split(" · ")[-1] for line in lines], ["paused (workers kept: impl)", "paused (workers kept)"])

    def test_status_starts_the_peer_before_finishing_the_local_report(self) -> None:
        authority = status_entry.PeerStatusAuthority(staff.snapshot(), role_map.RoleMap({"units": "claude2"}, "codex1"))
        self.allow_leaf(ShutdownSendLeaf.RUN_REMOTE)
        run_remote = remote.run_remote
        popen = subprocess.Popen[str]
        for local_error in (False, True):
            with self.subTest(local_error=local_error):
                started = Event()
                release_peer = Event()
                peer_finished = Event()
                peer_threads: list[Thread] = []
                children: list[subprocess.Popen[str]] = []

                def start_child(
                    command: list[str], *, stdin: int, stdout: int, stderr: int, text: bool,
                ) -> subprocess.Popen[str]:
                    if local_error:
                        command = [sys.executable, "-c", "import time; time.sleep(60)"]
                    child = popen(command, stdin=stdin, stdout=stdout, stderr=stderr, text=text)
                    children.append(child)
                    started.set()
                    return child

                def peer(
                    arguments: list[str], *, stdin: str,
                    cancellation: remote.RemoteCallCancellation | None = None,
                ) -> tuple[int, str]:
                    self.assertEqual(arguments, ["status", LOGIN, "--json", "--here"])
                    self.assertEqual(status_entry.decode_peer_status_authority(stdin), authority)
                    peer_threads.append(current_thread())
                    with patch.object(subprocess, "Popen", new=start_child):
                        result = run_remote(arguments, stdin=stdin, cancellation=cancellation)
                    if local_error:
                        _ = release_peer.wait()
                    peer_finished.set()
                    return result

                def local(login: str) -> Inventory:
                    if not started.wait(timeout=5):
                        self.fail("the peer must start before local inventory can finish")
                    self.assertIs(staff.snapshot(), authority.membership)
                    self.assertEqual(role_map.read_role_map(), authority.accounts)
                    if local_error:
                        raise OSError("local inventory failed")
                    report = empty_inventory()
                    report["login"] = login
                    return report

                with (patch.object(status_entry, "peer_status_authority", side_effect=lambda: authority),
                      patch.object(status_entry, "inventory", side_effect=local),
                      patch.object(remote, "run_remote", side_effect=peer),
                      patch.object(remote, "other_machine", return_value="Mac"),
                      redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors,
                      ThreadPoolExecutor(max_workers=1) as commands):
                    returned = Event()

                    def status() -> int:
                        try:
                            return shutdown.main(["status", LOGIN, "--json"])
                        finally:
                            returned.set()

                    command = commands.submit(status)
                    try:
                        if local_error:
                            if not returned.wait(timeout=5):
                                self.fail("status must return before the peer can finish")
                            self.assertEqual(command.result(), 2)
                            self.assertFalse(peer_finished.is_set())
                            self.assertTrue(peer_threads[0].daemon)
                            self.assertIsNotNone(children[0].poll(), "the SSH child must exit before status returns")
                            self.assertEqual(errors.getvalue(), "shutdown: local inventory failed\n")
                            self.assertEqual(output.getvalue(), "")
                        else:
                            self.assertEqual(command.result(), 0)
                            self.assertEqual(json.loads(output.getvalue()), [empty_inventory(), empty_inventory("Mac")])
                    finally:
                        for child in children:
                            if child.poll() is None:
                                child.kill()
                                _ = child.wait()
                        release_peer.set()
                        if started.is_set() and not peer_finished.wait(timeout=5):
                            self.fail("the peer did not finish after release")

    def test_account_label_resolution_selects_the_requested_family(self) -> None:
        self.write_note("claude2", LOGIN)
        self.write_note("codex2", "codex@example.com")

        def inventory_for(login: str) -> Inventory:
            self.assertEqual(login, LOGIN)
            return empty_inventory()

        with (
            patch.object(status_entry, "inventory", side_effect=inventory_for),
            redirect_stdout(io.StringIO()),
        ):
            result = shutdown.main(["status", "claude2", "--json", "--here"])
        self.assertEqual(result, 0)

        with (self.codex_roles(), patch.object(remote, "run_remote") as peer,
              patch.object(status_entry, "inventory") as claude, redirect_stdout(io.StringIO()) as output):
            self.assertEqual(shutdown.main(["status", "codex2"]), 0)
            self.assertIn("codex2 · codex@example.com", output.getvalue())
            self.assertIn("showrunner north · herdr agents · idle · not a checkout · codex2", output.getvalue())
            self.assertIn("producer west · herdr agents · idle · not a checkout · codex2", output.getvalue())
            self.assertNotIn("producer east", output.getvalue())
            peer.assert_not_called()
            claude.assert_not_called()
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(shutdown.main(["status", "codex9", "--here"]), 2)
        self.assertIn("unknown account codex9", errors.getvalue())

    @contextmanager
    def codex_roles(self) -> Generator[None]:
        owner = fixture_member("showrunner", name="north")
        rows = (owner, fixture_member("unit", name="south", parent=owner.id), fixture_member("producer", name="west"),
                fixture_member("producer", name="east"))
        agents = [{"pane_id": f"w1:p{i}", "agent": "codex", "agent_status": "idle",
                   "agent_session": herdr.ReportedAgentSession(row.current_session)}
                  for i, row in enumerate(rows)]
        def native(_owner: object, pane: dict[str, str]) -> pane_reader.NativeAgentProcess:
            identity = pane["session_id"]
            home = self.root / (".codex1" if identity == rows[-1].current_session else ".codex2")
            return pane_reader.NativeAgentProcess(pane_reader.PaneSessionReport(identity), "start", {"CODEX_HOME": str(home)})

        def account(home: Path) -> agent_accounts.KnownCodexAccount:
            return agent_accounts.KnownCodexAccount(home, "fixture@example.com", home.name.removeprefix("."))

        with (patch.object(herdr, "live_sessions", return_value=[{"name": "agents"}]),
              patch.object(worker_panes, "agent_inventory", return_value=agents),
              patch.object(pane_reader.HerdrReader, "result", return_value={"process_info": {}}),
              patch.object(pane_reader, "foreground_pane_owner", return_value=pane_reader.ProvedCodexForeground(
                  1234, ["codex"], str(self.root), ())),
              patch.object(pane_reader, "read_foreground_pane_owner", side_effect=native),
              patch.object(agent_accounts, "codex_account", side_effect=account)):
            yield

    def test_status_reports_local_labels_and_peer_homes_in_one_call(self) -> None:
        with (self.codex_roles(), patch.object(status_entry, "inventory", return_value=empty_inventory("Mac")),
              patch.object(agent_accounts, "codex_account", side_effect=AssertionError("Mac read a Codex account")),
              redirect_stdout(io.StringIO()) as mac):
            self.assertEqual(shutdown.main(["status", LOGIN, "--json", "--here", "--codex-homes"]), 0)
            self.assertIn("~/.codex2", mac.getvalue())
        with (self.codex_roles(), patch.object(status_entry, "inventory", return_value=empty_inventory()),
              patch.object(status_entry, "own_claude_account", return_value=Account("claude", LOGIN, "claude2")),
              patch.object(remote, "run_remote", return_value=(0, mac.getvalue())) as peer,
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(shutdown.main(["status"]), 0)
            peer.assert_called_once()
            self.assertEqual(peer.call_args.args[0], ["status", LOGIN, "--json", "--here", "--codex-homes"])
            local, other = output.getvalue().split("Mac:")
            for role in ("showrunner north", "producer west"):
                self.assertIn(f"{role} · herdr agents · idle · not a checkout · codex2", local)
                self.assertIn(f"{role} · herdr agents · idle · not a checkout · ~/.codex2", other)

    def test_codex_unit_reports_its_showrunner_as_the_production(self) -> None:
        with (self.codex_roles(), patch.object(status_entry, "inventory", return_value=empty_inventory("Mac")),
              redirect_stdout(io.StringIO()) as peer):
            self.assertEqual(shutdown.main(["status", LOGIN, "--json", "--here", "--codex-homes"]), 0)
        with (self.codex_roles(), patch.object(status_entry, "inventory", return_value=empty_inventory()),
              patch.object(status_entry, "own_claude_account", return_value=Account("claude", LOGIN, "claude2")),
              patch.object(remote, "run_remote", return_value=(0, peer.getvalue())),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(shutdown.main(["status", "--json"]), 0)
        reports = cast(list[Inventory], json.loads(output.getvalue()))
        self.assertEqual(len(reports), 2)
        for report in reports:
            rows = {row["name"]: row for row in report["sessions"]}
            self.assertEqual(rows["south"].get("production"), "north")
            self.assertEqual(rows["north"].get("production"), "north")
            self.assertNotIn("production", rows["west"])

    def test_status_without_codex_preserves_claude_lines(self) -> None:
        report = empty_inventory()
        for name in ("west", "east"):
            row = complete_session(host={"kind": "terminal"})
            row.update(kind="producer", name=name, session_id=name)
            report["sessions"].append(inventory.parse_session(row, name))
        with (patch.object(herdr, "live_sessions", return_value=[]),
              patch.object(status_entry, "own_claude_account", return_value=Account("claude", LOGIN, "claude2")),
              patch.object(status_entry, "inventory", return_value=report), redirect_stdout(io.StringIO()) as output):
            self.assertEqual(shutdown.main(["status", "--here"]), 0)
        self.assertEqual(output.getvalue(), f"claude2 · {LOGIN}\nnatedev:\n"
                         + "  producer west · terminal · idle · main ahead 0, 0 dirty\n"
                         + "  producer east · terminal · idle · main ahead 0, 0 dirty\n")

    def test_login_argument_is_accepted_without_a_note(self) -> None:
        def inventory_for(login: str) -> Inventory:
            self.assertEqual(login, "person@example.com")
            return empty_inventory()

        with (
            patch.object(status_entry, "inventory", side_effect=inventory_for),
            redirect_stdout(io.StringIO()),
        ):
            result = shutdown.main(
                ["status", "person@example.com", "--json", "--here"]
            )
        self.assertEqual(result, 0)

    def test_unknown_account_name_exits_two_with_guidance(self) -> None:
        errors = io.StringIO()
        with (
            redirect_stderr(errors),
            patch.object(
                status_entry,
                "inventory",
                side_effect=AssertionError("inventory must not run"),
            ),
        ):
            result = shutdown.main(["status", "claude2", "--here"])

        self.assertEqual(result, 2)
        self.assertEqual(
            errors.getvalue(),
            "shutdown: unknown account claude2: give a note label such as claude2, or a login\n",
        )

    def test_unreadable_own_account_exits_two(self) -> None:
        errors = io.StringIO()
        with (
            patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "current-session"}),
            redirect_stderr(errors),
            patch.object(
                status_entry,
                "own_claude_account",
                side_effect=UnreadableAccount(
                    "this process's Claude account is unreadable"
                ),
            ),
            patch.object(
                status_entry,
                "inventory",
                side_effect=AssertionError("inventory must not run"),
            ),
        ):
            result = shutdown.main(["status", "--here"])

        self.assertEqual(result, 2)
        self.assertEqual(
            errors.getvalue(),
            "shutdown: this process's Claude account is unreadable\n",
        )

    def test_remote_inventory_missing_unattributed_is_unavailable_with_reason(self) -> None:
        response = json.dumps(
            {
                "machine": "Mac",
                "login": LOGIN,
                "label": "claude2",
                "sessions": [],
            }
        )

        result, output, error = self.run_status(0, response)

        expected = {
            "machine": "Mac",
            "status": "unavailable",
            "rc": 0,
            "reason": "inventory.unattributed is missing",
        }
        self.assertEqual(result, 0)
        self.assertEqual(
            output,
            json.dumps([empty_recovery_inventory(), expected], sort_keys=True) + "\n",
        )
        self.assertEqual(error, "")

    def test_remote_inventory_with_malformed_session_is_unavailable_with_reason(self) -> None:
        response = json.dumps(
            {
                "machine": "Mac",
                "login": LOGIN,
                "label": "claude2",
                "sessions": [complete_session(host={"kind": 7})],
                "unattributed": [],
            }
        )

        result, output, error = self.run_status(0, response)

        expected = {
            "machine": "Mac",
            "status": "unavailable",
            "rc": 0,
            "reason": "inventory.sessions[0].host.kind must be a string",
        }
        self.assertEqual(result, 0)
        self.assertEqual(
            output,
            json.dumps([empty_recovery_inventory(), expected], sort_keys=True) + "\n",
        )
        self.assertEqual(error, "")

    def test_unattributed_session_renders_its_reason(self) -> None:
        report = empty_inventory()
        report["unattributed"] = [
            {"pid": 1234, "name": "mystery", "reason": "account unreadable"}
        ]
        output = io.StringIO()
        with (
            patch.object(status_entry, "inventory", return_value=report),
            redirect_stdout(output),
        ):
            result = shutdown.main(["status", LOGIN, "--here"])

        self.assertEqual(result, 0)
        self.assertIn(
            "  unknown account · 1234 mystery · account unreadable\n",
            output.getvalue(),
        )


    def test_reachable_remote_failure_is_unavailable_not_unreachable(self) -> None:
        result, output, error = self.run_status(3, "remote inventory failed")

        expected = {
            "machine": "Mac",
            "status": "unavailable",
            "rc": 3,
            "reason": "remote inventory failed",
        }
        self.assertEqual(result, 0)
        self.assertEqual(
            output,
            json.dumps([empty_recovery_inventory(), expected], sort_keys=True) + "\n",
        )
        self.assertEqual(error, "")

        _, plain, _ = self.run_status(3, "remote inventory failed", as_json=False)
        self.assertIn("Mac: unavailable (rc 3)\n", plain)

    def test_transport_failure_is_unreachable(self) -> None:
        result, output, error = self.run_status(255, "")

        self.assertEqual(result, 0)
        self.assertEqual(
            output,
            json.dumps(
                [empty_recovery_inventory(), {"machine": "Mac", "unreachable": True}],
                sort_keys=True,
            )
            + "\n",
        )
        self.assertEqual(error, "")

        _, plain, _ = self.run_status(255, "", as_json=False)
        self.assertIn("Mac: unreachable\n", plain)


if __name__ == "__main__":
    _ = unittest.main()

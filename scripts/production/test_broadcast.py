"""Prove group membership, sender identity, and one concurrent delivery per address."""
from __future__ import annotations

from scripts.lib.py_floor_test_support import interpreter_cache_environment
from scripts.lib import atomic_file, names, peer_reach
from scripts.lib.socket_test_support import short_socket_directory
from scripts.lib.test_names import fixture_names
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

import hashlib
import io
import json
import os
import shlex
import socket
import subprocess
import tempfile
import time
import unittest
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import cast, override
from unittest.mock import Mock, patch
from uuid import uuid4

from scripts.production import broadcast
from scripts.agents import remote
from scripts.herdr import herdr
from scripts.herdr.place import HerdrPlace
from scripts.lint.memory_test_support import write_config_fixture
from scripts.mac_test.mac_ssh_test_support import hidden_exit_codes, printed, real_exit_codes
from scripts.message import codex_daemon, review_hold, send, test_roster
from scripts.message import process_table
from scripts.message import roster
from scripts.message import session_send, sessions
from scripts.production import session_staff, staff
from scripts.production.development_roles import TEST_KINDS
from scripts.production.staff_test_support import fixture_member, fixture_worker, isolated_staff_file, recorded_showrunner

NO_SHOWRUNNER = roster.NoShowrunner()
NO_DIRECTOR = roster.NoDirector()
NO_CODEX_THREAD = roster.NoCodexThread()

# Every send must start before any can finish, proving deliveries run together.
SEND_STUB = """import hashlib, json, os, sys, time, uuid
from pathlib import Path
TEST_HANG_GUARD_SECS = __TEST_HANG_GUARD_SECS__
root = Path(os.environ["LOG"])
args = sys.argv[1:]
to = args[args.index("--to") + 1]
(root / ("started-" + hashlib.sha256(to.encode()).hexdigest())).touch()
deadline = time.monotonic() + TEST_HANG_GUARD_SECS
while len(list(root.glob("started-*"))) < int(os.environ["TOGETHER"]) and time.monotonic() < deadline:
    time.sleep(0.01)
(root / ("send-" + uuid.uuid4().hex + ".json")).write_text(json.dumps(args))
if "--broadcast-notice" in args and to in os.environ.get("NOTICE_FOR", "").split():
    print("BROADCAST_NOTICE", file=sys.stderr)
    print(f"KEPT: Saved the message for {to}. Offline.")
    raise SystemExit(0)
if to == os.environ.get("FAILED_FOR"):
    print("FAILED: fixture unavailable")
    raise SystemExit(3)
if to == os.environ.get("FAIL_FIRST_FOR"):
    try:
        (root / "first-send-failed").touch(exist_ok=False)
    except FileExistsError:
        pass
    else:
        print(f"send.py: no roster session has address {to}", file=sys.stderr)
        raise SystemExit(2)
if to == os.environ.get("UNCONFIRMED_WORKER"):
    print("FAILED: worker message delivery unconfirmed: prompt timed out. "
          "The message may already have arrived. Do not resend it.")
    raise SystemExit(3)
if to == os.environ.get("REFUSED") or len(list(root.glob("started-*"))) < int(os.environ["TOGETHER"]):
    print("QUEUED: relay timed out after 40 s")
    raise SystemExit(1)
if to == os.environ.get("RELAY_UNCONFIRMED"):
    print("QUEUED: relay exit 1: the relay made no SendMessage call")
    raise SystemExit(1)
if to == os.environ.get("SKIPPED_FOR"):
    print("SKIPPED: inside the repeat window")
    raise SystemExit(0)
if to == os.environ.get("REPLACED_FOR"):
    print("REPLACED: a newer message took its place")
    raise SystemExit(0)
if os.environ.get("TRACK_ACCEPTANCES"):
    delivery_id = args[args.index("--delivery-id") + 1] if "--delivery-id" in args else uuid.uuid4().hex
    receipt = root / ("accepted-" + hashlib.sha256(delivery_id.encode()).hexdigest())
    try:
        with receipt.open("x") as output:
            output.write(to + "\\n")
    except FileExistsError:
        print("SKIPPED: the earlier copy has durable acceptance")
        raise SystemExit(0)
if to in os.environ.get("KEPT_FOR", "").split():
    print(f"KEPT: {to} is in a review; delivered at its end")
else:
    if reason := os.environ.get("SEND_STAFF_ERROR"):
        print(f"send.py: staff lookup for {to!r}: {reason}", file=sys.stderr)
    print("SENT: delivered")
""".replace("__TEST_HANG_GUARD_SECS__", str(TEST_HANG_GUARD_SECS))


def entry(
    name: str, address: str, *, role: roster.Role = "freestanding", kind: str = "claude",
    showrunner: roster.ShowrunnerRelationship = NO_SHOWRUNNER,
    director: roster.DirectorRelationship = NO_DIRECTOR,
    thread: roster.CodexThread | roster.NoCodexThread = NO_CODEX_THREAD,
) -> roster.RosterEntry:
    return roster.RosterEntry(
        machine="fixture", kind=kind, role=role, name=name, status="working",
        reach=roster.Messageable(address), cwd="/fixture", showrunner=showrunner,
        director=director, assignment=(roster.WorkerAssignment("impl", "/fixture/run")
                                      if role == "worker" else roster.NotAWorker()),
        thread=thread,
        session=(roster.ClaudeSession(address.removeprefix("session:"))
                 if kind == "claude" and address.startswith("session:") else roster.NoClaudeSession()),
    )


class BroadcastTests(unittest.TestCase):
    root: Path = Path()
    rows: list[roster.RosterEntry] = []
    environment: dict[str, str] = {}
    problems: list[str] = []
    peer_rows: list[roster.RosterEntry] = []
    peer_problems: list[str] = []
    warnings: list[str] = []
    peer_warnings: list[str] = []
    refreshed_rows: list[roster.RosterEntry] | None = None
    refreshed_peer_rows: list[roster.RosterEntry] | None = None
    refresh_problems: list[str] = []
    peer_refresh_problems: list[str] = []

    @override
    def setUp(self) -> None:
        _ = self.enterContext(patch.object(names, "load_names", return_value=fixture_names()))
        _ = self.enterContext(real_exit_codes())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = (self.root / "send.py").write_text(SEND_STUB, encoding="utf-8")
        _ = (self.root / "ps").write_text("", encoding="utf-8")
        binaries = self.root / "bin"
        binaries.mkdir()
        (self.root / "peer-log").mkdir()
        peer_driver = binaries / "ssh"
        _ = peer_driver.write_text(
            f"#!/usr/bin/env {Path(__file__).resolve().parents[1] / 'lib/py'}\n"
            + "import base64, gzip, json, os, shlex, sys\n"
            + "from pathlib import Path\n"
            + "with open(os.environ['SSH_RECORD'], 'a') as log: log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            + "if code := os.environ.get('SSH_PEER_EXIT'): import atexit; atexit.register(print, '\\npeer_exit=' + ('0' if 'roster.py' in sys.argv[-1] else code))\n"
            + "if os.environ.get('SSH_FAIL'): print('ssh: connection refused', file=sys.stderr); raise SystemExit(255)\n"
            + "if 'roster.py' in sys.argv[-1]: print(base64.b64encode(gzip.compress(os.environ['SSH_SNAPSHOT'].encode())).decode() if '--gzip' in sys.argv[-1] else os.environ['SSH_SNAPSHOT']); raise SystemExit(0)\n"
            + "if 'SSH_LEGACY_STAFF_FAILURE' in os.environ: print(os.environ['SSH_LEGACY_STAFF_FAILURE']); raise SystemExit(1)\n"
            + "arguments = shlex.split(sys.argv[-1].removeprefix('(\\n').rsplit('\\n)\\n', 1)[0])\n"
            + "index = next(i for i, item in enumerate(arguments) if item.endswith('/broadcast.py'))\n"
            + "for item in arguments[:index]:\n"
            + "    if item.startswith('BROADCAST_') and '=' in item: key, value = item.split('=', 1); os.environ[key] = value\n"
            + "os.environ.pop('CODEX_THREAD_ID', None); os.environ.pop('CLAUDE_CODE_SESSION_ID', None)\n"
            + "os.environ['LOG'] = os.environ['PEER_LOG']; os.environ['TOGETHER'] = '1'\n"
            + "from scripts.production import broadcast\nfrom scripts.message import roster\n"
            + "if os.environ.get('FIXTURE_BROADCAST_RECEIPTS'):\n"
            + "    selects = broadcast.selects\n"
            + "    broadcast.selects = lambda group, row, *args, **kw: row.role == 'showrunner' if isinstance(group, broadcast.Showrunners) else selects(group, row, *args, **kw)\n"
            + "from scripts.lib import names\nfrom scripts.lib.test_names import fixture_names\n"
            + "names.load_names = lambda: fixture_names()\n"
            + "broadcast.SEND = Path(os.environ.get('BROADCAST_SEND') or os.environ['SAFE_PEER_SEND'])\n"
            + "roster.machine_name = lambda: 'mac'\n"
            + "roster.remote.other_machine = lambda: 'fixture'\n"
            + "reads = 0\n"
            + "def read_roster(environment, scope, **kwargs):\n"
            + "    global reads\n"
            + "    reads += 1\n"
            + "    snapshot = os.environ.get('SSH_REFRESH_SNAPSHOT') if reads > 1 else None\n"
            + "    if snapshot: assert reads == 2 and list(Path(os.environ['LOG']).glob('send-*.json'))\n"
            + "    return roster.RosterSnapshot.decode(snapshot or os.environ.get('SSH_DELIVERY_SNAPSHOT', os.environ['SSH_SNAPSHOT'])).result\n"
            + "roster.roster = read_roster\n"
            + "raise SystemExit(broadcast.main(arguments[index + 1:]))\n",
            encoding="utf-8",
        )
        peer_driver.chmod(0o755)
        staff_file = self.root / "empty-staff.json"
        _ = staff_file.write_text(staff.StaffSnapshot(()).encode(), encoding="utf-8")
        self.environment = {
            **interpreter_cache_environment(self.root / "cache"), "HOME": str(self.root), "PATH": f"{binaries}{os.pathsep}{os.environ.get('PATH', '')}",
            "SSH_RECORD": str(self.root / "ssh.jsonl"),
            "SSH_SNAPSHOT": roster.RosterSnapshot(roster.Roster([], [])).encode(),
            "PEER_LOG": str(self.root / "peer-log"), "SAFE_PEER_SEND": str(self.root / "send.py"),
            "BROADCAST_SEND": str(self.root / "send.py"), "LOG": str(self.root),
            "TOGETHER": "1", "CLAUDE_CODE_SESSION_ID": "id-natedev",
            "PROCESS_TABLE_PS": f"cat {self.root / 'ps'}",
            "NOTIFIER_SESSIONS_DIR": str(self.root / "sessions"),
            "NOTIFIER_STATE_DIR": str(self.root / "notifier"),
            "ROSTER_RUN_ROOT": str(self.root / "runs"),
            "ROSTER_CODEX_SOCKET": str(self.root / "no-daemon.sock"),
            "STAFF_FILE": str(staff_file),
        }
        self.rows = [
            entry("hana", "session:id-hana", role="showrunner",
                  showrunner=roster.RunsProduction("show")),
            entry("natedev", "session:id-natedev", role="showrunner",
                  showrunner=roster.RunsProduction("other")),
            entry("trunk", "session:id-trunk", role="unit director",
                  showrunner=roster.UnderShowrunner("show", "hana", "session:id-hana"),
                  director=roster.DirectsUnit("trunk")),
            entry("ups", "session:id-ups"),
            entry("fps-impl", "worker:run-a/fps-impl", role="worker", kind="codex",
                  showrunner=roster.UnderShowrunner("show", "hana", "session:id-hana"),
                  director=roster.UnderDirector("trunk", "trunk", "session:id-trunk"),
                  thread=roster.CodexThread("thread-worker")),
            entry("Codex window", "codex:thread-window", kind="codex",
                  thread=roster.CodexThread("thread-window")),
        ]
        self.problems, self.peer_problems, self.peer_rows = [], [], []
        self.warnings, self.peer_warnings = [], []
        self.refreshed_rows, self.refreshed_peer_rows = None, None
        self.refresh_problems, self.peer_refresh_problems = [], []
        _ = self.enterContext(cast(
            AbstractContextManager[object], patch.dict(os.environ, self.environment, clear=True),
        ))
        _ = self.enterContext(patch.object(broadcast, "SEND", self.root / "send.py"))
        _ = self.enterContext(patch.object(send, "STATE", self.root / "send-state"))
        _ = self.enterContext(patch.object(review_hold, "request_kept_delivery"))
        _ = self.enterContext(patch.object(roster, "machine_name", return_value="fixture"))
        _ = self.enterContext(patch.object(roster.remote, "other_machine", return_value="mac"))
        _ = self.enterContext(patch.object(process_table, "PS", ["cat", str(self.root / "ps")]))
        _ = self.enterContext(patch.object(
            process_table, "snapshot", side_effect=AssertionError("use the fake roster"),
        ))
        _ = self.enterContext(patch.object(
            codex_daemon, "loaded_sessions", side_effect=AssertionError("use the fake roster"),
        ))

    def use_fixture_peer_roster(self) -> None:
        """Read the peer list in memory. Delivery still runs in the peer process."""
        def read(environment: Mapping[str, str]) -> roster.Roster:
            return roster.RosterSnapshot.decode_peer(environment["SSH_SNAPSHOT"]).result

        _ = self.enterContext(patch.object(roster, "peer_roster", read))

    def fixture_roster(
        self, environment: Mapping[str, str], scope: roster.RosterScope, *,
        membership: staff.StaffSnapshot | None = None,
    ) -> roster.Roster:
        _ = membership
        local = roster.Roster(self.rows, self.problems, self.warnings)
        if isinstance(scope, roster.AllMachines):
            peer = roster.peer_roster(environment)
            return roster.Roster([*local.entries, *peer.entries], [*local.problems, *peer.problems],
                                 [*local.warnings, *peer.warnings])
        self.assertEqual(scope, roster.ThisMachine())
        return local

    def run_main(
        self, *arguments: str, here: bool = True, roster_reads: int | None = None, terminal: bool = False,
        **environment: str,
    ) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        os.environ["SSH_SNAPSHOT"] = roster.RosterSnapshot(
            roster.Roster(self.peer_rows, self.peer_problems, self.peer_warnings)).encode()
        if self.refreshed_peer_rows is not None or self.peer_refresh_problems:
            environment["SSH_REFRESH_SNAPSHOT"] = roster.RosterSnapshot(
                roster.Roster(self.peer_rows if self.refreshed_peer_rows is None else self.refreshed_peer_rows,
                              self.peer_refresh_problems, self.peer_warnings)).encode()
        reads = 0

        def read(environment: Mapping[str, str], scope: roster.RosterScope, *,
                 membership: staff.StaffSnapshot | None = None) -> roster.Roster:
            nonlocal reads
            reads += 1
            result = self.fixture_roster(environment, scope, membership=membership)
            if reads == 2 and (self.refreshed_rows is not None or self.refresh_problems):
                self.assertTrue(self.sends())
                return replace(result, entries=result.entries if self.refreshed_rows is None else self.refreshed_rows,
                               problems=self.refresh_problems)
            return result

        select = broadcast.selects

        def select_fixture(group: broadcast.BroadcastGroup, row: roster.RosterEntry, *args: object, **kwargs: object) -> bool:
            if isinstance(group, broadcast.Showrunners):
                return row.role == "showrunner"
            raise AssertionError((group, args, kwargs))

        with (patch.dict(os.environ, environment),
              patch.object(broadcast, "selects", select_fixture if environment.get("FIXTURE_BROADCAST_RECEIPTS") else select),
              patch.object(staff, "runtime_id", return_value=environment.get(
                  "CLAUDE_CODE_SESSION_ID", self.environment["CLAUDE_CODE_SESSION_ID"])),
              patch.object(roster, "roster", side_effect=read) as read_roster,
              patch.object(roster, "sender_identity", wraps=roster.sender_identity) as read_identity,
              patch.object(output, "isatty", return_value=terminal),
              redirect_stdout(output), redirect_stderr(errors)):
            result = broadcast.main([*(["--here"] if here else []), "--from", "natedev", *arguments])
        if result != 2:
            worker_flags = {"--all", "--agents", "--workers", "--all-workers"}
            refresh = "--announcement" in arguments and not worker_flags.isdisjoint(arguments)
            expected_reads = roster_reads if roster_reads is not None else 1 + int(refresh)
            self.assertEqual(read_roster.call_count, expected_reads)
            read_identity.assert_called_once()
        return result, output.getvalue(), errors.getvalue()

    def sends(self) -> list[list[str]]:
        commands = [cast(list[str], json.loads(path.read_text(encoding="utf-8")))
                    for path in self.root.glob("send-*.json")]
        for command in commands:
            self.assertEqual(command[:1], ["--to"])
            self.assertEqual(command[2:4], ["--from", "natedev"])
            if "--announcement" in command[4:-2]:
                self.assertEqual(command[4:-2], ["--here", "--announcement"])
            else:
                self.assertEqual(command[4:-3], ["--here", "--broadcast-notice"])
                self.assertRegex(command[-3], r"^broadcast:[0-9a-f]{32}:[0-9a-f]{64}$")
            self.assertEqual(command[-2], "--text")
        return commands

    def sent_texts(self) -> dict[str, str]:
        commands = self.sends()
        addresses = [command[1] for command in commands]
        self.assertEqual(len(addresses), len(set(addresses)), "an address was sent twice")
        return {command[1]: command[command.index("--text") + 1] for command in commands}

    def producer_staff_file(self, members: Mapping[str, str]) -> str:
        record = staff.StaffSnapshot(tuple(
            staff.StaffRow(staff.native_id(str(uuid4())), "producer", name, staff.StaffRoot(),
                           current_session=staff.native_id(session))
            for name, session in members.items()
        ))
        path = self.root / "staff.json"
        _ = path.write_text(record.encode(), encoding="utf-8")
        return str(path)

    def test_agents_exclude_producers_and_include_staff_sessions(self) -> None:
        producer = entry("producer", "session:producer", role="producer")
        self.assertFalse(broadcast.selects(broadcast.Agents(), producer))
        self.assertTrue(broadcast.selects(broadcast.Producers(), producer, {"producer"}))
        self.assertTrue(broadcast.selects(broadcast.AllRoles(), producer))
        self.assertTrue(broadcast.selects(broadcast.Agents(), entry("staff", "session:staff", role="session")))

    def test_producers_reach_both_machines_by_current_staff_session(self) -> None:
        sender, local, peer, offline = (str(uuid4()) for _ in range(4))
        self.rows.extend([
            entry("natedev", f"session:{sender}"),
            entry("local", f"session:{local}"),
            entry("peer", "session:unregistered"),
        ])
        peer_row = replace(entry("peer", f"codex:{peer}", kind="codex", thread=roster.CodexThread(peer)),
                           machine="mac")
        self.peer_rows = [peer_row, peer_row]
        staff_file = self.producer_staff_file({
            "natedev": sender, "local": local, "peer": peer, "offline": offline,
        })
        message = "From the user (via natedev): Keep these words."
        result, output, errors = self.run_main("--producers", message, here=False,
                                              STAFF_FILE=staff_file, CLAUDE_CODE_SESSION_ID=sender)
        self.assertEqual((result, errors), (0, ""), output)
        expected = f"{message}\n\nSent directly to producers on fixture and mac; do not pass it on."
        self.assertEqual(self.sent_texts(), {f"session:{local}": expected})
        self.assertEqual([(command[1], command[-1]) for command in self.peer_sends()], [(f"codex:{peer}", expected)])
        self.assertRegex(output.splitlines()[-2], r"^2 sent in \d+ s$")

    def test_producer_broadcast_uses_one_staff_snapshot(self) -> None:
        session = staff.native_id(str(uuid4()))
        address = f"session:{session}"
        member = staff.StaffRow(staff.native_id(str(uuid4())), "producer", "local", staff.StaffRoot(),
                                current_session=session)
        membership = staff.StaffSnapshot((member,))
        unreadable = staff.StaffUnreadable("cannot read the staff fixture")
        local = roster.Roster([entry(member.name, address)], [])
        for first_read in (unreadable, membership):
            with self.subTest(first_read=first_read):
                output, errors = io.StringIO(), io.StringIO()
                with (patch.object(staff, "initial_snapshot", side_effect=[first_read, membership]) as read,
                      patch.object(roster, "_local_roster", return_value=local) as build,
                      redirect_stdout(output), redirect_stderr(errors)):
                    result = broadcast.main(["--here", "--from", "natedev", "--producers", "Review update."])
                read.assert_called_once_with()
                self.assertNotIn("producers - none on this machine", output.getvalue())
                if isinstance(first_read, staff.StaffUnreadable):
                    self.assertEqual(result, 1, output.getvalue())
                    self.assertIn(f"producers - NOT sent: staff membership: {unreadable}", output.getvalue())
                    build.assert_not_called()
                    self.assertEqual(self.sends(), [])
                else:
                    self.assertEqual((result, errors.getvalue()), (0, ""), output.getvalue())
                    build.assert_called_once()
                    supplied = cast(staff.StaffSnapshot, build.call_args.kwargs["membership"])
                    self.assertIs(supplied, membership)
                    self.assertEqual([command[1] for command in self.sends()], [address])

    def test_producer_with_open_review_reports_held_on_the_peer(self) -> None:
        peer = str(uuid4())
        self.peer_rows = [replace(entry("registry name", f"session:{peer}"), machine="mac")]
        staff_file = self.producer_staff_file({"reviewing": peer})
        result, output, errors = self.run_main("--producers", "Review update.", here=False,
                                              STAFF_FILE=staff_file, KEPT_FOR=f"session:{peer}")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertIn(f"mac: reviewing [session:{peer}] - held: in a review", output)
        self.assertEqual([command[1] for command in self.peer_sends()], [f"session:{peer}"])
        self.assertRegex(output.splitlines()[-2], r"^0 sent in \d+ s$")

    def test_all_reaches_every_role_at_once_and_never_the_sender(self) -> None:
        worker = self.rows[4]
        inactive = {
            "closed": "closed",
            "stopped": "stopped; pane w1:p2",
            "unknown": "unknown; pane w1:p3: process evidence is unavailable",
            "incomplete": "incomplete: pane evidence is incomplete",
        }
        for state, reason in inactive.items():
            closure = roster.WorkerClosure.CONFIRMED if state == "closed" else roster.WorkerClosure.UNCONFIRMED
            self.rows.append(replace(worker, name=f"{state} worker", status=reason,
                                     reach=roster.CannotReceiveMessages(reason),
                                     thread=roster.CodexThread(f"thread-{state}"), worker_closure=closure))
        result, output, errors = self.run_main("--all", "From the user: stop builds.", TOGETHER="5")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(set(self.sent_texts()), {
            "session:id-hana", "session:id-trunk", "session:id-ups",
            "worker:run-a/fps-impl", "codex:thread-window",
        })
        for state in inactive:
            with self.subTest(state=state):
                self.assertNotIn(f"{state} worker", output)
        self.assertRegex(output.splitlines()[-2], r"^5 sent in \d+ s$")
        for text in self.sent_texts().values():
            self.assertTrue(text.startswith("From the user: stop builds.\n\n"))
            self.assertIn("showrunner", text)
            self.assertIn("unit director", text)
            self.assertIn("agent", text)

    def test_configured_director_display_changes_report_without_changing_recipients(self) -> None:
        with patch.object(names, "runtime_names", return_value=fixture_names(director="coordinator")):
            result, output, errors = self.run_main("--units", "fixture update")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertIn("show · trunk · coordinator [session:id-trunk] - sent", output)
        self.assertEqual(set(self.sent_texts()), {"session:id-trunk"})
        self.assertEqual(self.rows[2].role, "unit director")

    def test_audience_display_rename_changes_empty_report_without_changing_selection(self) -> None:
        self.rows = []
        original = fixture_names()
        configured = names.Names(original.jobs, {**original.audiences, "showrunners": ("production leads", "showrunners")})
        with patch.object(names, "runtime_names", return_value=configured):
            result, output, errors = self.run_main("--showrunners", "fixture update")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertIn("production leads - none on this machine", output)
        self.assertEqual(self.sent_texts(), {})

    def test_report_shows_each_job_and_address_once(self) -> None:
        result, output, errors = self.run_main("--all", "stop")
        self.assertEqual((result, errors), (0, ""), output)
        lines = output.splitlines()[:-2]
        self.assertIn("session:id-ups - sent", lines)
        self.assertIn("codex:thread-window - sent", lines)
        self.assertIn("show · trunk · unit director [session:id-trunk] - sent", lines)
        self.assertIn("show · showrunner [session:id-hana] - sent", lines)
        for line in lines:
            self.assertNotIn("[session:id-ups]", line)
            self.assertNotIn("[codex:thread-window]", line)
            self.assertLessEqual(line.count("unit director"), 1)
            self.assertLessEqual(line.count("showrunner"), 1)

    def test_audiences_use_organizational_role_even_when_names_and_jobs_disagree(self) -> None:
        base = self.rows[0]
        rows = [
            replace(base, name="misleading-impl", role="showrunner"),
            replace(base, name="code6", role="unit director",
                    showrunner=roster.UnderShowrunner("show", "runner", "session:runner")),
            replace(base, name="showrunner", role="worker", assignment=roster.WorkerAssignment(
                "review", "/run", "review", "code6"),
                    director=roster.UnderDirector("roles", "director", "session:director")),
            replace(base, name="unit-director", role="freestanding"),
        ]
        for group, expected in ((broadcast.Showrunners(), {"misleading-impl"}),
                                (broadcast.UnitDirectors(), {"code6"}),
                                (broadcast.Workers(), {"showrunner"}),
                                (broadcast.WorkersOfUnit("session:director", "roles", "fixture"), {"showrunner"}),
                                (broadcast.Agents(), {"showrunner", "unit-director"}),
                                (broadcast.TopLevel(), {"misleading-impl", "unit-director"}),
                                (broadcast.AllRoles(), {row.name for row in rows})):
            with self.subTest(group=group):
                self.assertEqual({row.name for row in rows if broadcast.selects(group, row)}, expected)

    def test_staff_test_kind_excludes_a_stale_roster_role_from_broadcast(self) -> None:
        stale_roles: tuple[roster.Role, ...] = ("freestanding", "showrunner", "unit director", "worker")
        for kind, stale in zip(TEST_KINDS, stale_roles, strict=True):
            with self.subTest(kind=kind):
                identity = staff.StaffId(str(uuid4()))
                member = staff.StaffRow(identity, kind, "fixture-renamed-member", staff.STAFF_ROOT,
                                        current_session=identity)
                record = staff.StaffSnapshot((member,))
                shown = replace(entry(member.name, f"session:{identity}", role=stale), staff_address=f"staff:{identity}")
                serialized = roster.RosterSnapshot(roster.Roster([replace(shown, role=kind)], [])).encode()
                received, = roster.RosterSnapshot.decode(serialized).result.entries
                for group in (broadcast.AllRoles(), broadcast.Producers(), broadcast.Showrunners(),
                              broadcast.UnitDirectors(), broadcast.Workers(), broadcast.TopLevel(), broadcast.Agents()):
                    self.assertFalse(broadcast.selects(group, shown, (identity,), membership=record))
                    self.assertFalse(broadcast.selects(group, received, (identity,)))

    def test_prefixed_live_showrunner_uses_its_native_address(self) -> None:
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        live = fixture_member("showrunner", name="fixture-live")
        live = staff.rename(live.id, "i1716-fixture-live")
        test = fixture_member("test_showrunner", name="fixture-test")
        self.rows = [replace(entry(row.name, f"session:{row.current_session}", role="showrunner"),
                             staff_address=f"staff:{row.id}") for row in (live, test)]
        result, output, errors = self.run_main("--showrunners", "Finish the work")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(list(self.sent_texts()), [f"session:{live.current_session}"])

    def test_delivery_prints_shown_name_beside_unchanged_address(self) -> None:
        worker = replace(self.rows[4], assignment=roster.WorkerAssignment("test", "/fixture/run", "test", "test"))
        self.rows = [worker]
        result, output, errors = self.run_main("--workers", "finish")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertIn("show · trunk · worker test", output)
        self.assertIn("worker:run-a/fps-impl", output)
        self.assertEqual(set(self.sent_texts()), {"worker:run-a/fps-impl"})

    def test_a_registry_file_that_cannot_be_read_is_skipped(self) -> None:
        self.problems = ["sessions/broken.json: invalid JSON"]
        result, output, errors = self.run_main("--all", "stop")
        self.assertEqual(result, 0, output + errors)
        self.assertEqual(len(self.sends()), 5)
        self.assertEqual(errors.splitlines(), ["broadcast: roster: sessions/broken.json: invalid JSON"])

    def test_peer_saves_failures_before_the_final_report(self) -> None:
        identifier = uuid4().hex
        digest = "b" * 64
        receipt = f"peer-report:broadcast:{identifier}:{digest}"
        for target in ("session:first", "session:second", "session:first"):
            send.save_broadcast_failure(target, "job", "Report.", receipt)
        self.assertEqual(broadcast.main(["--read-notices", identifier]), 1)
        _ = broadcast.save_peer_notices(identifier, [], complete=True)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(broadcast.main(["--read-notices", identifier]), 0)
        self.assertEqual(json.loads(output.getvalue()), [f"BROADCAST_NOTICE={digest} session:first",
                                                        f"BROADCAST_NOTICE={digest} session:second"])
        self.assertFalse(send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER))))

    def test_peer_exits_one_after_saving_a_failure_before_the_report(self) -> None:
        self.peer_rows = [replace(entry("peer", "session:peer"), machine="mac")]
        run_process = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        digest = hashlib.sha256(b"Report.").hexdigest()

        def stop_peer(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[0] == "ssh" and "BROADCAST_NOTICE_ID=" in command[-1]:
                identifier = command[-1].split("BROADCAST_NOTICE_ID=")[1].split()[0]
                send.save_broadcast_failure("session:peer", "natedev", "Report.",
                                            f"peer-report:broadcast:{identifier}:{digest}")
                return subprocess.CompletedProcess(command, 1, "", "")
            return run_process(command, **options)

        path = send.queue_path(send.staff_queue_key(send.PENDING_READER))
        with patch.object(subprocess, "run", side_effect=stop_peer):
            result, output, errors = self.run_main("--all", "Report.", here=False)
        self.assertEqual((result, errors), (1, ""), output)
        pending, = send.read_queue(path)
        identifier = (pending["key"] or "").split(":")[-2]
        self.assertEqual(broadcast.main(["--read-notices", identifier]), 1)
        with patch.object(peer_reach, "run", return_value=(1, "", "")):
            self.assertEqual(send.recover_broadcast_notice(pending).outcome, "retry")
        for reply in (printed(1, "[]"), "[]"):
            with self.subTest(reply=reply), hidden_exit_codes(), patch.object(send, "run", return_value=(0, reply, "")):
                self.assertEqual(send.recover_broadcast_notice(pending).outcome, "retry")
        self.assertEqual(send.read_queue(path), [pending])
        _ = broadcast.save_peer_notices(identifier, [], complete=True)
        with redirect_stdout(io.StringIO()) as report:
            self.assertEqual(broadcast.main(["--read-notices", identifier]), 0)
        with (patch.object(peer_reach, "run", return_value=(0, report.getvalue(), "")),
              patch.object(send, "keep_for_reader") as notice):
            _ = send.recover_broadcast_notice(pending)
            _ = send.recover_broadcast_notice(pending)
        notice.assert_called_once()
        self.assertEqual(notice.call_args.args[:3], ("mac session:peer", "natedev", "Report."))
        self.assertFalse(send.read_queue(path))

    def test_timeout_after_first_peer_failure_keeps_both_bodies_until_the_report_is_complete(self) -> None:
        self.peer_rows = [replace(entry("peer", "session:peer"), machine="mac")]
        run_process = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        probes: list[str] = []

        def fail(identifier: str, body: str, target: str) -> None:
            digest = hashlib.sha256(body.encode()).hexdigest()
            send.save_broadcast_failure(target, "natedev", body, f"peer-report:broadcast:{identifier}:{digest}")

        def cut_ssh(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[0] == "ssh" and "BROADCAST_NOTICE_ID=" in command[-1]:
                identifier = command[-1].split("BROADCAST_NOTICE_ID=")[1].split()[0]
                if "BROADCAST_RECOVER_PROOF=1" not in command[-1]:
                    fail(identifier, "Update.", "session:peer")
                    raise subprocess.TimeoutExpired(command, 120)
                probes.append(identifier)
            return run_process(command, **options)

        path = send.queue_path(send.staff_queue_key(send.PENDING_READER))
        with (patch.object(broadcast, "_peer_has_recorded_tests", return_value=True),
              patch.object(subprocess, "run", side_effect=cut_ssh),
              patch.object(send, "keep_for_reader") as notice):
            result, output, errors = self.run_main("--all", "Update.", "--units", "Units.", here=False)
            self.assertEqual((result, errors), (1, ""), output)
            identifier, = probes
            pending = send.read_queue(path)
            self.assertCountEqual([row["text"] for row in pending], ["Update.", "Units."])
            self.assertEqual(broadcast.main(["--read-notices", identifier]), 1)
            notice.assert_not_called()
            fail(identifier, "Units.", "session:unit")
            _ = broadcast.save_peer_notices(identifier, [], complete=True)
            with redirect_stdout(io.StringIO()) as report:
                self.assertEqual(broadcast.main(["--read-notices", identifier]), 0)
            with patch.object(peer_reach, "run", return_value=(0, report.getvalue(), "")):
                for row in pending:
                    _ = send.recover_broadcast_notice(row)
                    _ = send.recover_broadcast_notice(row)
            self.assertCountEqual([call.args[:3] for call in notice.call_args_list],
                                  [("mac session:peer", "natedev", "Update."), ("mac session:unit", "natedev", "Units.")])
            self.assertFalse(send.read_queue(path))

    def test_one_reader_notice_per_body_lists_failures_on_both_machines(self) -> None:
        self.peer_rows = [replace(entry("peer", "session:peer"), machine="mac")]
        with patch.object(send, "keep_for_reader") as notice:
            result, output, errors = self.run_main(
                "--all", "Update.", "--units", "Units.", here=False,
                NOTICE_FOR="session:id-hana session:id-trunk session:id-ups session:peer",
                KEPT_FOR="worker:run-a/fps-impl")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertNotIn("BROADCAST_NOTICE", output)
        self.assertEqual(notice.call_count, 2)
        self.assertFalse(send.read_queue(send.queue_path(send.staff_queue_key(send.PENDING_READER))))
        targets = {cast(str, call.args[2]): set(cast(str, call.args[0]).split(", "))
                   for call in notice.call_args_list}
        self.assertEqual(targets, {"Update.": {"session:id-hana", "session:id-ups", "mac session:peer"},
                                   "Units.": {"session:id-trunk"}})

    def test_kept_messages_report_storage_without_increasing_the_sent_count(self) -> None:
        peer = replace(entry("Mac Claude", "session:mac-claude"), machine="mac")
        rows = self.rows
        for flags, kept, unconfirmed, local_names, expected_exit, sent_count in (
            ([], "session:id-hana session:mac-claude", "", (), 0, 4),
            (["--announcement"], "", "session:mac-claude", ("ups",), 1, 1),
            (["--announcement"], "session:id-hana", "session:mac-claude", ("hana", "ups"), 1, 1),
        ):
            with self.subTest(flags=flags, kept=kept, unconfirmed=unconfirmed):
                self.rows = [row for row in rows if row.name in local_names] if local_names else rows
                self.peer_rows = [replace(peer, registry_name=roster.RegistryName("bond")) if flags else peer]
                result, output, errors = self.run_main(
                    *flags, "--all", "Review update.", here=False, KEPT_FOR=kept, RELAY_UNCONFIRMED=unconfirmed,
                )
                self.assertEqual((result, errors), (expected_exit, ""), output)
                if not flags:
                    self.assertRegex(output.splitlines()[-2], rf"^{sent_count} sent, 2 kept for later delivery in \d+ s$")
                    self.assertRegex(output, r"\[session:id-hana\] - kept: in a review")
                    self.assertIn("mac: session:mac-claude - kept: in a review", output)
                    continue
                self.assertEqual(output.splitlines()[-1], f"Sent to {sent_count} sessions.")
                reason = "queued: relay exit 1: the relay made no SendMessage call"
                self.assertIn(f"mac: bond [session:mac-claude] - not reached: {reason}", output)
                self.assertIn("ups - sent", output)
                missing = f"mac: bond [session:mac-claude] ({reason})"
                if kept:
                    missing = f"hana (kept: in a review) | {missing}"
                self.assertEqual([line for line in output.splitlines() if "Sessions not reached" in line],
                                 ["Sessions not reached - " + missing])
                self.assertNotIn("mac: NOT sent: exit 1", output)

    def test_skipped_and_replaced_messages_do_not_increase_the_sent_count(self) -> None:
        self.rows = [entry("Local Claude", "session:local-claude")]
        self.peer_rows = [replace(entry("Mac Claude", "session:mac-claude"), machine="mac")]
        for flags, expected_exit in (((), 0), (("--announcement",), 1)):
            with self.subTest(flags=flags):
                result, output, errors = self.run_main(
                    *flags, "--all", "The build is ready.", here=False,
                    SKIPPED_FOR="session:local-claude", REPLACED_FOR="session:mac-claude",
                )
                self.assertEqual((result, errors), (expected_exit, ""), output)
                lines = output.splitlines()
                if flags:
                    self.assertEqual(lines[-1], "Sent to 0 sessions.")
                    self.assertIn("  mac: 0 sessions - sent", lines)
                    self.assertIn("  Local Claude - not reached: skipped: inside the repeat window", lines)
                    self.assertIn("  mac: session:mac-claude - not reached: replaced: a newer message took its place", lines)
                    self.assertEqual([line for line in lines if line.startswith(broadcast.NOT_REACHED_SUMMARY)], [
                        "Sessions not reached - Local Claude (skipped: inside the repeat window) | "
                        + "mac: session:mac-claude (replaced: a newer message took its place)",
                    ])
                else:
                    self.assertRegex(lines[-2], r"^0 sent in \d+ s$")
                    self.assertRegex(output, r"(?m)^mac: 0 sent in \d+ s$")
                    self.assertEqual(lines[:2], [
                        "session:local-claude - skipped: inside the repeat window",
                        "mac: session:mac-claude - skipped: a newer message took its place",
                    ])

    def test_library_send_returns_the_skip_reason(self) -> None:
        for reason, expected in (("inside the repeat window", "inside the repeat window"), ("", "skipped")):
            with self.subTest(reason=reason):
                done = subprocess.CompletedProcess(["send.py"], 0, f"SKIPPED: {reason}\n", "")
                with patch.object(subprocess, "run", return_value=done):
                    self.assertEqual(broadcast.send("session:claude", "natedev", "The build is ready."), expected)

    def test_broadcast_reports_uncertain_arrival(self) -> None:
        report = 'CODEX_ARRIVAL {"recipient":"codex:recipient","reason":"incomplete scan"}'
        done = subprocess.CompletedProcess(["send.py"], 0, "SENT: accepted\n", report)
        with patch.object(subprocess, "run", return_value=done):
            attempt = broadcast._send_message("codex:recipient", "fixture", "Report")  # pyright: ignore[reportPrivateUsage]
        self.assertEqual(attempt.outcome, "sent")
        self.assertIn("Arrival is not sure for codex:recipient", attempt.detail)
        self.assertIn("incomplete scan", attempt.detail)

    def test_peer_outcomes_survive_colons_in_session_names(self) -> None:
        output = [
            "Build: Mac [session:build] - skipped: inside the repeat window - retry later",
            "Test - held: Mac [session:test] - sent",
            "Review: Mac [session:review] - kept: in a review",
            "Producer: Mac [session:producer] - held: in a review",
            "Release: Mac [session:release] - NOT sent: relay failed",
        ]
        done = subprocess.CompletedProcess(["ssh"], 1, "\n".join(output), "")
        group = broadcast.WorkersOfUnit("session:director", "build", "mac")
        with (patch.object(roster, "roster", side_effect=self.fixture_roster),
              patch.object(subprocess, "run", return_value=done)):
            deliveries = broadcast.broadcast("natedev", {group: "The build is ready."})
        self.assertEqual([delivery.outcome for delivery in deliveries], ["skipped", "sent", "kept", "held", "NOT sent"])

    def test_announcement_keeps_peer_delivery_statuses(self) -> None:
        self.rows = []
        lines = [
            "Review: Mac [session:review] - kept: in a review",
            "Producer: Mac [session:producer] - held: in a batch",
            "Build: Mac [session:build] - skipped: the earlier copy has durable acceptance",
        ]
        done = subprocess.CompletedProcess(["ssh"], 0, "\n".join(lines), "")
        with patch.object(subprocess, "run", return_value=done):
            code, output, errors = self.run_main("--announcement", "--showrunners", "Update", here=False, roster_reads=1)
        self.assertEqual((code, errors), (1, ""), output)
        for line in lines:
            self.assertIn(f"  mac: {line}", output)
        self.assertIn("Sessions not reached - mac: Review: Mac [session:review] (kept: in a review) | "
                      + "mac: Producer: Mac [session:producer] (held: in a batch)", output)
        self.assertIn("Sent to 0 sessions.", output)

    def test_showrunners_with_no_members_say_none_and_send_nothing(self) -> None:
        self.rows = [row for row in self.rows if row.role != "showrunner"]
        result, output, errors = self.run_main("--showrunners", "stop")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(self.sends(), [])
        self.assertEqual(output.splitlines()[:-2], ["showrunners - none on this machine"])
        self.assertRegex(output.splitlines()[-2], r"^0 sent in \d+ s$")

    def test_empty_showrunners_are_reported_while_unit_directors_are_sent(self) -> None:
        self.rows = [row for row in self.rows if row.role != "showrunner"]
        result, output, errors = self.run_main("--units", "A", "--showrunners", "B")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(set(self.sent_texts()), {"session:id-trunk"})
        self.assertTrue(self.sent_texts()["session:id-trunk"].startswith("A\n\n"))
        self.assertEqual(output.splitlines()[:-2], [
            "show · trunk · unit director [session:id-trunk] - sent", "showrunners - none on this machine",
        ])
        self.assertRegex(output.splitlines()[-2], r"^1 sent in \d+ s$")

    def test_a_group_with_only_the_sender_says_none(self) -> None:
        self.rows = [entry("natedev", "session:id-natedev", role="showrunner",
                           showrunner=roster.RunsProduction("other"))]
        result, output, errors = self.run_main("--showrunners", "stop")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(self.sends(), [])
        self.assertEqual(output.splitlines()[:-2], ["showrunners - none on this machine"])
        self.assertRegex(output.splitlines()[-2], r"^0 sent in \d+ s$")

    def test_a_unit_with_no_workers_says_none_for_its_scoped_group(self) -> None:
        worker = self.rows[4]
        nonworkers = [row for row in self.rows if row.role != "worker"]
        closed = replace(worker, status="closed", reach=roster.CannotReceiveMessages("closed"),
                         worker_closure=roster.WorkerClosure.CONFIRMED)
        for case, workers in (("no workers", ()), ("only closed workers", (closed,))):
            with self.subTest(case=case):
                self.rows = [*nonworkers, *workers]
                result, output, errors = self.run_main("--of", "trunk", "--workers", "finish")
                self.assertEqual((result, errors), (0, ""), output)
                self.assertEqual(self.sends(), [])
                self.assertEqual(output.splitlines()[:-2], ["workers of trunk - none on this machine"])
                self.assertRegex(output.splitlines()[-2], r"^0 sent in \d+ s$")

    def test_empty_groups_are_named_once_in_command_line_order(self) -> None:
        self.rows = []
        result, output, errors = self.run_main(
            "--top-level", "top", "--agents", "agents", "--all", "all",
            "--workers", "workers", "--units", "units", "--showrunners", "runners",
        )
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(self.sends(), [])
        self.assertEqual(output.splitlines()[:-2], [
            "top level - none on this machine", "agents - none on this machine",
            "all roles - none on this machine", "workers - none on this machine",
            "unit directors - none on this machine", "showrunners - none on this machine",
        ])
        self.assertRegex(output.splitlines()[-2], r"^0 sent in \d+ s$")

    def test_a_group_overridden_by_a_later_flag_is_still_nonempty(self) -> None:
        self.rows = [entry("hana", "session:id-hana", role="showrunner",
                           showrunner=roster.RunsProduction("show"))]
        result, output, errors = self.run_main("--all", "all", "--showrunners", "runners")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(set(self.sent_texts()), {"session:id-hana"})
        self.assertTrue(self.sent_texts()["session:id-hana"].startswith("runners\n\n"))
        self.assertEqual(output.splitlines()[:-2], ["show · showrunner [session:id-hana] - sent"])

    def test_each_role_gets_its_own_version(self) -> None:
        result, output, errors = self.run_main("--showrunners", "count your agents", "--units", "finish your agents")
        self.assertEqual((result, errors), (0, ""), output)
        texts = self.sent_texts()
        self.assertEqual(set(texts), {"session:id-hana", "session:id-trunk"})
        self.assertTrue(texts["session:id-hana"].startswith("count your agents\n\n"))
        self.assertTrue(texts["session:id-trunk"].startswith("finish your agents\n\n"))
        for text in texts.values():
            self.assertIn("showrunner", text)
            self.assertIn("unit director", text)

    def test_a_role_flag_after_all_gives_that_role_its_own_version(self) -> None:
        result, output, errors = self.run_main("--all", "Codex is back", "--agents", "carry on")
        self.assertEqual((result, errors), (0, ""), output)
        texts = self.sent_texts()
        for address in ("session:id-hana", "session:id-trunk"):
            self.assertTrue(texts[address].startswith("Codex is back\n\n"))
        for address in ("session:id-ups", "worker:run-a/fps-impl", "codex:thread-window"):
            self.assertTrue(texts[address].startswith("carry on\n\n"))

    def test_one_role_alone_is_told_the_other_was_not_sent_it(self) -> None:
        for flag, address, inside, outside in (
            ("--showrunners", "session:id-hana", "showrunner", "unit director"),
            ("--units", "session:id-trunk", "unit director", "showrunner"),
        ):
            with self.subTest(flag=flag):
                result, output, errors = self.run_main(flag, "merge freeze")
                self.assertEqual((result, errors), (0, ""), output)
                latest = next(command[command.index("--text") + 1] for command in self.sends() if command[1] == address)
                closing = latest.split("\n\n")[-1]
                self.assertIn(inside, closing)
                self.assertNotIn(outside, closing)
        self.assertEqual(len(self.sends()), 2)

    def test_a_delivery_that_fails_is_named_with_its_reason(self) -> None:
        result, output, _errors = self.run_main(
            "--showrunners", "stop", "--units", "stop", REFUSED="session:id-trunk",
        )
        self.assertEqual(result, 1)
        self.assertIn("show · trunk · unit director [session:id-trunk] - NOT sent: QUEUED: relay timed out after 40 s", output)
        self.assertIn("show · showrunner [session:id-hana] - sent", output)

    def test_any_other_arguments_print_the_usage(self) -> None:
        for arguments in ([], ["--everyone", "a"], ["--all"], ["--all", "a", "--units"],
                          ["--workers", "a", "--of", "trunk"],
                          ["--production", "hana", "--workers", "a"],
                          ["--units", "a", "--production", "hana"]):
            with self.subTest(arguments=arguments):
                result, _output, errors = self.run_main(*arguments)
                self.assertEqual(result, 2)
                self.assertIn("usage: broadcast.py", errors)
        self.assertEqual(self.sends(), [])

    def test_codex_worker_identity_wins_over_its_inherited_director_session(self) -> None:
        result, output, errors = self.run_main(
            "--all", "stop", CODEX_THREAD_ID="thread-worker", CLAUDE_CODE_SESSION_ID="id-trunk",
        )
        self.assertEqual((result, errors), (0, ""), output)
        texts = self.sent_texts()
        self.assertNotIn("worker:run-a/fps-impl", texts)
        self.assertIn("session:id-trunk", texts)
        self.assertEqual(len(texts), 5)

    def test_daemon_codex_sender_is_left_out(self) -> None:
        result, output, errors = self.run_main("--agents", "stop", CODEX_THREAD_ID="thread-window")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(set(self.sent_texts()), {"session:id-ups", "worker:run-a/fps-impl"})

    def test_plain_shell_leaves_nobody_out_even_when_from_matches_a_name(self) -> None:
        result, output, errors = self.run_main("--all", "stop", CLAUDE_CODE_SESSION_ID="", CODEX_THREAD_ID="")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(len(self.sent_texts()), 6)
        self.assertIn("session:id-natedev", self.sent_texts())

    def test_a_session_sharing_the_senders_name_is_still_sent(self) -> None:
        self.rows.append(entry("natedev", "session:other-natedev"))
        result, output, errors = self.run_main("--all", "stop")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertIn("session:other-natedev", self.sent_texts())
        self.assertNotIn("session:id-natedev", self.sent_texts())

    def test_all_workers_include_claude_codex_and_orphans_but_no_directors(self) -> None:
        self.rows.extend([
            entry("claude-worker", "session:worker", role="worker",
                  director=roster.UnderDirector("trunk", "trunk", "session:id-trunk")),
            entry("orphan", "worker:orphan/impl", role="worker", kind="codex"),
        ])
        result, output, errors = self.run_main("--workers", "finish")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(set(self.sent_texts()), {"session:worker", "worker:orphan/impl", "worker:run-a/fps-impl"})
        self.assertTrue(all("worker" in text.split("\n\n")[-1] for text in self.sent_texts().values()))

    def test_same_named_workers_are_selected_by_their_director_address(self) -> None:
        self.rows = [
            entry("director", "session:director-a", role="unit director", director=roster.DirectsUnit("unit-a")),
            entry("director", "session:director-b", role="unit director", director=roster.DirectsUnit("unit-b")),
            entry("impl", "worker:run-a/impl", role="worker", kind="codex",
                  director=roster.UnderDirector("unit-a", "director", "session:director-a")),
            entry("impl", "worker:run-b/impl", role="worker", kind="codex",
                  director=roster.UnderDirector("unit-b", "director", "session:director-b")),
            entry("orphan", "worker:orphan/impl", role="worker", kind="codex"),
            entry("runner", "session:runner", role="showrunner", showrunner=roster.RunsProduction("production")),
            entry("unhosted director", "session:unhosted", role="unit director",
                  showrunner=roster.ProductionWithoutRunningShowrunner("gone"),
                  director=roster.DirectsUnit("unhosted")),
        ]
        result, output, errors = self.run_main("--of", "unit-a", "--workers", "finish A",
                                               "--of", "session:director-b", "--workers", "finish B")
        self.assertEqual((result, errors), (0, ""), output)
        texts = self.sent_texts()
        self.assertEqual(set(texts), {"worker:run-a/impl", "worker:run-b/impl"})
        self.assertTrue(texts["worker:run-a/impl"].startswith("finish A\n\n"))
        self.assertTrue(texts["worker:run-b/impl"].startswith("finish B\n\n"))
        self.assertIn("workers of unit-a", texts["worker:run-a/impl"])

    def test_of_accepts_a_unique_director_name(self) -> None:
        result, output, errors = self.run_main("--of", "trunk", "--workers", "finish")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(set(self.sent_texts()), {"worker:run-a/fps-impl"})

    def test_scoped_broadcast_excludes_a_test_director_and_its_workers_on_both_hosts(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        real_root = self.root / "real-roster"
        real_root.mkdir()
        fixture = test_roster.RosterTests("runTest")
        with (patch.object(test_roster.RosterTests, "class_root", real_root),
              patch.object(test_roster.RosterTests, "built_world", None),
              patch.object(test_roster.RosterTests, "built_environment", dict[str, str]())):
            try:
                fixture.setUp()
                document = fixture.root / "private-production.md"
                _ = document.write_text("- **Merge branch:** main\n")
                runner = recorded_showrunner(f"{prefix}-runner", document)
                checkout = fixture.root / "director"
                checkout.mkdir()
                host = remote.local_machine()
                unit = fixture_member("test_unit", name=f"{prefix}-director", parent=runner.id,
                                      worktree=staff.PresentWorktree(host, checkout))
                unit = staff.publish_owner(unit, unit.current_session, "codex", host, started_at=datetime.now(timezone.utc))
                backend = staff.CodexBackend(fixture.root / "codex")
                local = fixture_worker(f"{prefix}-local", unit.id, backend=backend)
                legacy = fixture_worker(f"{prefix}-legacy", unit.id, backend=backend)
                other_checkout = fixture.root / "other-director"
                other_checkout.mkdir()
                other_unit = fixture_member("test_unit", name=f"{prefix}-other-director", parent=runner.id,
                                            worktree=staff.PresentWorktree(host, other_checkout))
                other = fixture_worker(f"{prefix}-other", other_unit.id, backend=backend)
                for index, child in enumerate((local, legacy, other), start=70):
                    fixture.pane_world.add(child, f"w1:p{index}", family="codex")
                daemons = [codex_daemon.DaemonSession(unit.current_session, str(checkout), "idle")]
                daemon = codex_daemon.CodexDaemon(fixture.root / "codex", fixture.root / "codex.sock")
                with (patch.object(codex_daemon, "read_daemons", return_value=[codex_daemon.DaemonRead(daemon, daemons)]),
                      patch.object(process_table, "snapshot", return_value={})):
                    observed = roster.roster(os.environ, roster.ThisMachine(), membership=staff.snapshot())
                by_name = {item.name: item for item in observed.entries}
                self.assertIn(unit.name, list(by_name), observed.diagnostics)
                for child in (local, legacy, other):
                    self.assertEqual(by_name[child.name].role, "test_worker")
                shown = by_name[unit.name]
                self.assertEqual(shown.role, "test_unit")
                self.rows = [shown, by_name[local.name]]
                self.peer_rows = [replace(by_name[child.name], machine="mac") for child in (legacy, other)]
            finally:
                fixture.doCleanups()
        result, _, errors = self.run_main("--of", unit.name, "--workers", "Finish this unit", here=False)
        self.assertEqual(result, 2, errors)
        self.assertIn(f"unknown unit {unit.name}", errors)
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.peer_sends(), [])

    def test_partial_broadcast_prints_a_retry_and_identical_broadcasts_deliver_independently(self) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        config_dir = Path(os.environ["CONF_DIR"])
        for config in ("machines", "send"):
            _ = write_config_fixture(config_dir / f"{config}.conf")
        _ = write_config_fixture(config_dir / "staff.conf", "# range: 1..\ndelivery_receipt_days=7\n")
        _ = write_config_fixture(config_dir / "send_repeat_guard.conf", "# whole: 3..\nrepeat_count=10\n")
        _ = fixture_member("test_showrunner", name="natedev")
        row = fixture_member("test_showrunner", name=f"{prefix}-showrunner")
        row = staff.publish_owner(row, row.current_session, "codex", "natedev", started_at=datetime.now(timezone.utc))
        ready = fixture_member("test_showrunner", name=f"{prefix}-ready")
        ready = staff.publish_owner(ready, ready.current_session, "codex", "natedev", started_at=datetime.now(timezone.utc))
        address = f"staff:{row.id}"
        ready_address = f"staff:{ready.id}"
        daemon = codex_daemon.CodexDaemon(self.root / "daemon", self.root / "codex.sock")
        legacy = entry("legacy-showrunner", "session:legacy-showrunner", role="showrunner")
        self.rows = [replace(entry(owner.name, f"codex:{owner.current_session}", role="showrunner", kind="codex",
                                   thread=roster.CodexThread(owner.current_session)),
                             staff_address=f"staff:{owner.id}", daemon=daemon) for owner in (row, ready)]
        self.rows.append(legacy)
        attempts: dict[str, list[str]] = {address: [], ready_address: []}
        delivered: list[str] = []
        legacy_attempts: list[str] = []
        refuse = True
        refuse_legacy = False
        delivery_lock = Lock()
        run = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def queue(_daemon: codex_daemon.CodexDaemon, thread: str, text: str, *,
                  before_request: Callable[[], None], **_options: object) -> codex_daemon.Queued | codex_daemon.QueueFailed:
            before_request()
            self.assertIn(thread, (row.current_session, ready.current_session))
            self.assertIn("Finish this work", text)
            if refuse and thread == row.current_session:
                return codex_daemon.QueueFailed("fixture stopped accepting messages")
            delivered.append(thread)
            return codex_daemon.Queued()

        def run_delivery(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if str(broadcast.SEND) not in command:
                return run(command, **kwargs)
            options = send.parse(command[command.index(str(broadcast.SEND)) + 1:])
            if options.to == "session:legacy-showrunner":
                legacy_attempts.append(options.delivery_id)
                if refuse_legacy:
                    return subprocess.CompletedProcess(command, 3, "FAILED: fixture unavailable\n", "")
                return subprocess.CompletedProcess(command, 0, "SENT: fixture accepted\n", "")
            with (delivery_lock, patch.object(roster, "roster", return_value=roster.Roster(self.rows, [])),
                  patch.object(send, "sender_stamp", return_value=send.UnavailableSender())):
                attempts[options.to].append(options.delivery_id)
                result = send.send(options)
            return subprocess.CompletedProcess(command, send.EXIT[result.outcome],
                                               f"{result.outcome.upper()}: {result.detail}\n", "")

        with (patch.object(subprocess, "run", side_effect=run_delivery),
              patch.object(send, "STATE", self.root / "send-state"),
              patch.object(send, "machine", return_value="natedev"),
              patch.object(codex_daemon, "client_attached", return_value=codex_daemon.ClientPresence.ATTACHED),
              patch.object(codex_daemon, "queue", side_effect=queue)):
            args = ("--showrunners", "Finish this work")
            result, output, errors = self.run_main(*args, FIXTURE_BROADCAST_RECEIPTS="1")
            self.assertEqual((result, errors), (1, ""), output)
            self.assertEqual(delivered, [ready.current_session])
            ready_id, = attempts[ready_address]
            self.assertTrue(staff.delivery_recorded(ready.id, ready_id))
            self.assertEqual(legacy_attempts, [""])
            retry_line, = [line for line in output.splitlines() if line.startswith(broadcast.RETRY_LINE)]
            command = shlex.split(retry_line.removeprefix(broadcast.RETRY_LINE))
            self.assertEqual(command[2:6], [str(session_send.PYTHON_LAUNCHER),
                                            str(Path(broadcast.__file__).resolve()), "--here", "--from"])
            self.assertEqual(command[6], "natedev")
            retry_key, _, retry_id = command[1].partition("=")
            self.assertEqual((command[0], retry_key), ("env", "BROADCAST_DELIVERY_ID"))
            refuse = False
            newcomer = fixture_member("test_showrunner", name=f"{prefix}-new")
            newcomer = staff.publish_owner(newcomer, newcomer.current_session, "codex", "natedev",
                                           started_at=datetime.now(timezone.utc))
            newcomer_address = f"staff:{newcomer.id}"
            attempts[newcomer_address] = []
            self.rows.append(replace(entry(newcomer.name, f"codex:{newcomer.current_session}", role="showrunner",
                kind="codex", thread=roster.CodexThread(newcomer.current_session)),
                staff_address=newcomer_address, daemon=daemon))
            result, output, errors = self.run_main(*command[7:], BROADCAST_DELIVERY_ID=retry_id, FIXTURE_BROADCAST_RECEIPTS="1")
            _ = self.rows.pop()
            self.assertEqual(attempts[newcomer_address], [])
            self.assertEqual((result, errors), (0, ""), output)
            self.assertEqual(delivered, [ready.current_session, row.current_session])
            self.assertEqual(legacy_attempts, [""])
            for count in (2, 3):
                with self.subTest(independent_deliveries=count):
                    result, output, errors = self.run_main(*args, FIXTURE_BROADCAST_RECEIPTS="1")
                    self.assertEqual((result, errors), (0, ""), output)
                    self.assertCountEqual(delivered, [row.current_session, ready.current_session] * count)
            refuse_legacy = True
            result, output, errors = self.run_main(*args, FIXTURE_BROADCAST_RECEIPTS="1")
            self.assertEqual((result, errors), (1, ""), output)
            self.assertIn("fixture unavailable", output)
            self.assertNotIn(broadcast.RETRY_LINE, output)
            for owner in (row, ready):
                first, retry, second, third, mixed = attempts[f"staff:{owner.id}"]
                self.assertEqual(first, retry)
                self.assertEqual(len({first, second, third, mixed}), 4)
                for delivery_id in (first, second, third, mixed):
                    self.assertTrue(staff.delivery_recorded(owner.id, delivery_id))
            _ = staff.rename(row.id, "live-broadcast-recipient")
            before = list(delivered)
            result, output, errors = self.run_main(*args, BROADCAST_DELIVERY_ID=retry_id, FIXTURE_BROADCAST_RECEIPTS="1")
            self.assertEqual((result, errors), (0, ""), output)
            self.assertIn(f"{address} - skipped: the earlier copy has durable acceptance", output)
            self.assertEqual(delivered, before)
            for saved_attempts in (attempts[address], attempts[ready_address]):
                self.assertEqual(saved_attempts[-1], saved_attempts[0])
        self.assertEqual(legacy_attempts, ["", "", "", ""])

    def test_recipient_proof_write_failure_reports_failure_without_a_retry_id(self) -> None:
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        member = fixture_member("test_showrunner", name="fixture-proof-failure")
        address = f"staff:{member.id}"
        self.rows = [replace(entry(member.name, f"session:{member.current_session}", role="showrunner"), staff_address=address)]
        for peer in (False, True):
            with self.subTest(peer=peer):
                with patch.object(atomic_file, "create_text_atomic", side_effect=OSError("fixture proof write failed")):
                    if peer:
                        result, output, errors = self.run_main("--showrunners", "Finish this work", FAILED_FOR=address,
                            BROADCAST_CLOSING_MACHINES="natedev and mac", BROADCAST_DELIVERY_ID=uuid4().hex,
                            FIXTURE_BROADCAST_RECEIPTS="1")
                    else:
                        result, output, errors = self.run_main("--showrunners", "Finish this work", FAILED_FOR=address,
                                                              FIXTURE_BROADCAST_RECEIPTS="1")
                self.assertEqual((result, errors), (1, ""), output)
                self.assertIn("broadcast recipient proof - NOT sent: fixture proof write failed", output)
                self.assertNotIn(broadcast.RETRY_LINE, output)
                self.assertNotIn(broadcast.PEER_RETRY_PROOF, errors)

    def test_peer_partial_broadcast_prints_the_retry_command(self) -> None:
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        members = [fixture_member("test_showrunner", name=f"fixture-peer-{role}") for role in ("ready", "unreached")]
        accepted, refused = (f"staff:{row.id}" for row in members)
        self.rows = []
        self.peer_rows = [replace(entry(row.name, f"session:{row.current_session}", role="showrunner"),
                                  machine="mac", staff_address=f"staff:{row.id}") for row in members]
        result, output, errors = self.run_main("--showrunners", "Finish this work", here=False, FAILED_FOR=refused,
                                               FIXTURE_BROADCAST_RECEIPTS="1")
        self.assertEqual((result, errors), (1, ""), output)
        self.assertIn(" - sent", output)
        self.assertIn(" - NOT sent", output)
        retry_line, = [line for line in output.splitlines() if line.startswith(broadcast.RETRY_LINE)]
        command = shlex.split(retry_line.removeprefix(broadcast.RETRY_LINE))
        self.assertEqual(command[2:], [str(session_send.PYTHON_LAUNCHER), str(Path(broadcast.__file__).resolve()),
                                       "--from", "natedev", "--showrunners", "Finish this work"])
        key, separator, delivery_id = command[1].partition("=")
        self.assertEqual((command[0], key, separator), ("env", "BROADCAST_DELIVERY_ID", "="))
        self.assertTrue(delivery_id)
        sends = self.peer_sends()
        self.assertCountEqual([args[1] for args in sends], [accepted, refused])
        for args in sends:
            self.assertEqual(args[args.index("--delivery-id") + 1], f"broadcast:{delivery_id}:{args[1]}")

    def assert_peer_retry_after_lost_reply(self, *, include_legacy: bool, include_unproved: bool = False,
                                          lose_dispositions: bool = False) -> None:
        prefix = f"i1716-{uuid4().hex[:8]}-5a"
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        started = datetime.now(timezone.utc)
        ready = fixture_member("test_showrunner", name=f"{prefix}-ready")
        waiting = fixture_member("test_showrunner", name=f"{prefix}-unreached")
        ready = staff.publish_owner(ready, ready.current_session, "claude", "mac", started_at=started)
        waiting = staff.publish_owner(waiting, waiting.current_session, "claude", "mac", started_at=started)
        accepted, refused = f"staff:{ready.id}", f"staff:{waiting.id}"
        legacy = f"session:{uuid4()}"
        self.rows = []
        self.peer_rows = [replace(entry(member.name, f"session:{member.current_session}", role="showrunner"),
                                  machine="mac", staff_address=f"staff:{member.id}")
                          for member in (ready, waiting)]
        if include_legacy:
            self.peer_rows.append(replace(entry("live-showrunner", legacy, role="showrunner"), machine="mac"))
        if include_unproved:
            unproved = fixture_member("test_showrunner", name="fixture-unproved")
            self.peer_rows.append(replace(entry(unproved.name, f"session:{unproved.current_session}", role="showrunner"), machine="mac"))
        run_process = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        lost = False

        def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            nonlocal lost
            result = run_process(command, **options)
            if command[0] == "ssh" and "/production/broadcast.py" in command[-1] and not lost:
                lost = True
                self.assertIn(" - sent", result.stdout)
                if lose_dispositions:
                    saved, = (self.root / ".local/state/broadcast-deliveries").glob("*.results.json")
                    saved.unlink()
                return subprocess.CompletedProcess(command, 255, "", "ssh: fixture lost the reply\n")
            return result

        with patch.object(subprocess, "run", side_effect=run):
            result, output, errors = self.run_main("--showrunners", "Finish this work", here=False,
                                                   FAILED_FOR=refused, TRACK_ACCEPTANCES="1", FIXTURE_BROADCAST_RECEIPTS="1")
            self.assertEqual((result, errors), (1, ""), output)
            self.assertTrue(lost)
            self.assertIn("fixture lost the reply", output)
            if include_unproved:
                self.assertNotIn(broadcast.RETRY_LINE, output)
                return
            if include_legacy:
                disposition = "legacy delivery outcome is unknown" if lose_dispositions else "sent"
                self.assertIn(f"live-showrunner - {disposition}", output)
            retry_line, = [line for line in output.splitlines() if line.startswith(broadcast.RETRY_LINE)]
            command = shlex.split(retry_line.removeprefix(broadcast.RETRY_LINE))
            start = command.index(str(Path(broadcast.__file__).resolve()))
            variables = dict(word.split("=", 1) for word in command[1:start - 1])
            delivery_id = variables["BROADCAST_DELIVERY_ID"]
            first = self.peer_sends()
            self.assertCountEqual([args[1] for args in first], [accepted, refused, *([legacy] if include_legacy else [])])
            self.assertEqual(command[start + 1:start + 3], ["--from", "natedev"])
            with patch.dict(os.environ, variables):
                result, output, errors = self.run_main(*command[start + 3:], here=False, TRACK_ACCEPTANCES="1",
                                                       FIXTURE_BROADCAST_RECEIPTS="1")
            self.assertEqual((result, errors), (0, ""), output)

        commands = self.peer_sends()
        accepts = [path.read_text().strip() for path in (self.root / "peer-log").glob("accepted-*")]
        self.assertCountEqual(accepts, [accepted, refused, *([legacy] if include_legacy else [])])
        self.assertGreaterEqual(sum(args[1] == refused for args in commands), 2)
        self.assertEqual(sum(args[1] == legacy for args in commands), int(include_legacy))
        for args in commands:
            if args[1] != legacy:
                self.assertEqual(args[args.index("--delivery-id") + 1], f"broadcast:{delivery_id}:{args[1]}")

    def test_lost_peer_reply_recovers_the_combined_notice_without_another_send(self) -> None:
        self.peer_rows = [replace(entry("peer", "session:peer"), machine="mac")]
        run_process = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

        def lose_reply(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            result = run_process(command, **options)
            if command[0] == "ssh" and "BROADCAST_NOTICE=" in result.stderr:
                return subprocess.CompletedProcess(command, 255, "", "ssh: fixture lost the reply")
            return result

        with (patch.object(subprocess, "run", side_effect=lose_reply),
              patch.object(send, "defer_broadcast_notice") as defer):
            result, output, errors = self.run_main("--all", "Report.", here=False, NOTICE_FOR="session:id-ups session:peer")
        self.assertEqual((result, errors), (1, ""), output)
        self.assertNotIn(broadcast.RETRY_LINE, output)
        self.assertEqual(len(self.ssh_calls()), 1)
        defer.assert_called_once()
        self.assertEqual(defer.call_args.args[:3], ("session:id-ups", "natedev", "Report."))
        _, identifier, digest = cast(str, defer.call_args.args[3]).split(":")
        with redirect_stdout(io.StringIO()) as report:
            self.assertEqual(broadcast.main(["--read-notices", identifier]), 0)
        self.assertEqual(json.loads(report.getvalue()), [f"BROADCAST_NOTICE={digest} session:peer"])
        self.assertEqual(len(self.peer_sends()), 1)

    def test_lost_sole_peer_reply_keeps_the_recorded_retry_ids(self) -> None:
        self.assert_peer_retry_after_lost_reply(include_legacy=False)

    def test_lost_peer_reply_without_recipient_proof_keeps_the_base_output(self) -> None:
        self.assert_peer_retry_after_lost_reply(include_legacy=False, include_unproved=True)

    def test_lost_mixed_peer_reply_never_retries_the_legacy_send(self) -> None:
        self.assert_peer_retry_after_lost_reply(include_legacy=True)

    def test_lost_mixed_peer_reply_reports_an_unsaved_legacy_outcome(self) -> None:
        self.assert_peer_retry_after_lost_reply(include_legacy=True, lose_dispositions=True)

    def test_socketless_directors_workers_are_selected_by_session_identity(self) -> None:
        self.rows = [replace(row, reach=roster.CannotReceiveMessages("no messaging socket"))
                     if row.role == "unit director" else row for row in self.rows]
        result, output, errors = self.run_main("--of", "session:id-trunk", "--workers", "finish")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(set(self.sent_texts()), {"worker:run-a/fps-impl"})
        self.assertTrue(self.sent_texts()["worker:run-a/fps-impl"].startswith("finish\n\n"))
        self.assertIn("workers of trunk", self.sent_texts()["worker:run-a/fps-impl"])

    def test_socketless_directors_workers_are_selected_by_name_and_unit(self) -> None:
        self.rows = [replace(row, reach=roster.CannotReceiveMessages("no messaging socket"))
                     if row.role == "unit director" else row for row in self.rows]
        for target in ("trunk", "session:id-trunk"):
            with self.subTest(target=target):
                result, output, errors = self.run_main("--of", target, "--workers", target)
                self.assertEqual((result, errors), (0, ""), output)
                commands = self.sends()
                self.assertTrue(all(command[1] == "worker:run-a/fps-impl" for command in commands))
                self.assertEqual(sum(command[command.index("--text") + 1].startswith(target + "\n\n")
                                     for command in commands), 1)
        self.assertEqual(len(self.sends()), 2)

    def test_socketless_directors_keep_their_session_addresses_in_usage_errors(self) -> None:
        self.rows = [replace(row, reach=roster.CannotReceiveMessages("no messaging socket")) for row in (
            entry("director", "session:director-a", role="unit director", director=roster.DirectsUnit("unit")),
            entry("director", "session:director-b", role="unit director", director=roster.DirectsUnit("unit")),
        )]
        for target in ("director", "unit", "missing"):
            with self.subTest(target=target):
                result, _output, errors = self.run_main("--of", target, "--workers", "finish")
                self.assertEqual(result, 2)
                self.assertIn("session:director-a", errors)
                self.assertIn("session:director-b", errors)
                self.assertIn("matches more than one unit director" if target != "missing" else "known units", errors)
        self.assertEqual(self.sends(), [])

    def test_of_matching_two_directors_is_a_usage_error_with_both_addresses(self) -> None:
        self.rows.extend([
            entry("trunk", "session:second-trunk", role="unit director",
                  director=roster.DirectsUnit("trunk"),
                  showrunner=roster.UnderShowrunner("other", "natedev", "session:id-natedev")),
        ])
        for target in ("trunk", "trunk"):
            with self.subTest(target=target):
                result, _output, errors = self.run_main("--of", target, "--workers", "finish")
                self.assertEqual(result, 2)
                self.assertIn("session:id-trunk", errors)
                self.assertIn("session:second-trunk", errors)
        self.assertEqual(self.sends(), [])

    def test_unknown_unit_names_the_known_units(self) -> None:
        self.use_fixture_peer_roster()
        result, _output, errors = self.run_main("--of", "unknown", "--workers", "finish")
        self.assertEqual(result, 2)
        self.assertIn("unknown", errors)
        self.assertIn("trunk", errors)
        self.assertEqual(self.sends(), [])
        with self.subTest(scope="production"):
            self.peer_rows = [replace(entry("remote runner", "session:remote-runner", role="showrunner",
                                           showrunner=roster.RunsProduction("remote")), machine="mac")]
            result, _output, errors = self.run_main("--production", "unknown", "--units", "finish", here=False)
            self.assertEqual(result, 2)
            self.assertIn("unknown production unknown; known showrunners:", errors)
            for address in ("session:id-hana", "session:id-natedev", "session:remote-runner"):
                self.assertIn(address, errors)
            self.assertEqual(self.sends() + self.peer_sends(), [])

    def test_broadcast_omits_blind_reviewers(self) -> None:
        for name, relationship in (
            ("reviewer", roster.UnderDirector("trunk", "trunk", "session:id-trunk")),
            ("orphan reviewer", roster.NoDirector()),
        ):
            self.rows.append(replace(
                entry(name, "", role="worker", kind="codex", director=relationship),
                reach=roster.CannotReceiveMessages("blind reviewer"),
            ))
        result, output, errors = self.run_main("--workers", "finish")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(set(self.sent_texts()), {"worker:run-a/fps-impl"})
        self.assertNotIn("reviewer", output)
        self.assertRegex(output.splitlines()[-2], r"^1 sent in \d+ s$")

    def test_workers_group_with_only_a_worker_between_turns_is_empty(self) -> None:
        self.rows = [replace(
            entry("waiting", "", role="worker", kind="codex",
                  director=roster.UnderDirector("trunk", "trunk", "session:id-trunk")),
            reach=roster.CannotReceiveMessages("between turns; its unit director resumes it"),
        )]
        result, output, errors = self.run_main("--workers", "finish")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(self.sends(), [])
        self.assertEqual(output.splitlines()[:-2], ["workers - none on this machine"])
        self.assertRegex(output.splitlines()[-2], r"^0 sent in \d+ s$")

    def test_top_level_includes_independent_directors_but_excludes_workers_and_codex(self) -> None:
        self.rows.extend([
            entry("solo", "session:solo", role="unit director", director=roster.DirectsUnit("solo")),
            entry("unhosted", "session:unhosted", role="unit director", director=roster.DirectsUnit("unhosted"),
                  showrunner=roster.ProductionWithoutRunningShowrunner("gone")),
            entry("claude worker", "session:worker", role="worker"),
        ])
        result, output, errors = self.run_main("--top-level", "heads up")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(set(self.sent_texts()), {"session:id-hana", "session:id-ups", "session:solo", "session:unhosted"})
        self.assertTrue(all("top level" in text for text in self.sent_texts().values()))

    def test_all_top_level_showrunners_deliver_once_using_last_selecting_text(self) -> None:
        result, output, errors = self.run_main(
            "--all", "everyone", "--top-level", "top", "--showrunners", "runners",
        )
        self.assertEqual((result, errors), (0, ""), output)
        texts = self.sent_texts()
        self.assertEqual(len(texts), 5)
        self.assertTrue(texts["session:id-hana"].startswith("runners\n\n"))
        self.assertTrue(texts["session:id-ups"].startswith("top\n\n"))
        for address in ("session:id-trunk", "worker:run-a/fps-impl", "codex:thread-window"):
            self.assertTrue(texts[address].startswith("everyone\n\n"))


    def ssh_calls(self) -> list[list[str]]:
        log = self.root / "ssh.jsonl"
        return [cast(list[str], json.loads(line)) for line in log.read_text().splitlines()] if log.exists() else []

    def peer_sends(self) -> list[list[str]]:
        return [cast(list[str], json.loads(path.read_text())) for path in (self.root / "peer-log").glob("send-*.json")]

    def peer_worker_groups(self) -> tuple[broadcast.WorkersOfUnit, broadcast.WorkersOfUnit]:
        self.peer_rows = [
            replace(entry("director A", "session:director-a", role="unit director",
                          director=roster.DirectsUnit("unit-a")), machine="mac"),
            replace(entry("director B", "session:director-b", role="unit director",
                          director=roster.DirectsUnit("unit-b")), machine="mac"),
            replace(entry("impl", "worker:run-a/impl", role="worker", kind="codex",
                          director=roster.UnderDirector("unit-a", "director A", "session:director-a")), machine="mac"),
            replace(entry("impl", "worker:run-b/impl", role="worker", kind="codex",
                          director=roster.UnderDirector("unit-b", "director B", "session:director-b")), machine="mac"),
            replace(entry("orphan", "worker:orphan/impl", role="worker", kind="codex"), machine="mac"),
        ]
        return (broadcast.WorkersOfUnit("session:director-a", "unit-a", "mac"),
                broadcast.WorkersOfUnit("session:director-b", "unit-b", "mac"))

    def assert_peer_worker_texts(
        self, texts: Mapping[broadcast.BroadcastGroup, str], expected: Mapping[str, str],
    ) -> None:
        self.rows = []
        os.environ["SSH_SNAPSHOT"] = roster.RosterSnapshot(roster.Roster(self.peer_rows, [])).encode()
        with patch.object(roster, "roster", side_effect=self.fixture_roster):
            deliveries = broadcast.broadcast("natedev", texts)
        self.assertTrue(all(delivery.outcome != "NOT sent" for delivery in deliveries), deliveries)
        self.assertEqual(self.sends(), [])
        calls = self.ssh_calls()
        self.assertEqual(len(calls), 1, "the mapping must replay through one fake SSH call")
        self.assertIn("broadcast.py", calls[0][-1])
        self.assertIn("--here", shlex.split(calls[0][-1]))
        commands = self.peer_sends()
        self.assertCountEqual([command[1] for command in commands], expected)
        actual: dict[str, str] = {}
        for command in commands:
            self.assertIn("--here", command)
            text = command[command.index("--text") + 1]
            actual[command[1]] = text.partition("\n\n")[0]
        self.assertEqual(actual, expected)

    def test_peer_all_workers_after_a_unit_scope_reaches_every_worker_once(self) -> None:
        unit_a, _unit_b = self.peer_worker_groups()
        self.assert_peer_worker_texts(
            {unit_a: "unit text", broadcast.Workers(): "all workers text"},
            {"worker:run-a/impl": "all workers text", "worker:run-b/impl": "all workers text",
             "worker:orphan/impl": "all workers text"},
        )

    def test_peer_unit_scope_after_all_workers_overrides_only_its_own_workers(self) -> None:
        unit_a, _unit_b = self.peer_worker_groups()
        self.assert_peer_worker_texts(
            {broadcast.Workers(): "all workers text", unit_a: "unit text"},
            {"worker:run-a/impl": "unit text", "worker:run-b/impl": "all workers text",
             "worker:orphan/impl": "all workers text"},
        )

    def test_peer_two_unit_scopes_keep_each_units_workers_and_text_separate(self) -> None:
        unit_a, unit_b = self.peer_worker_groups()
        self.assert_peer_worker_texts(
            {unit_a: "A text", unit_b: "B text"},
            {"worker:run-a/impl": "A text", "worker:run-b/impl": "B text"},
        )

    def test_broadcast_replays_showrunner_and_director_texts_in_one_ssh_call(self) -> None:
        self.peer_rows = [
            replace(entry("peer runner", "session:peer-runner", role="showrunner"), machine="mac"),
            replace(entry("peer director", "session:peer-director", role="unit director"), machine="mac"),
        ]
        os.environ["SSH_SNAPSHOT"] = roster.RosterSnapshot(roster.Roster(self.peer_rows, [])).encode()
        with (patch.object(staff, "runtime_id", return_value="id-natedev"),
              patch.object(roster, "roster", side_effect=self.fixture_roster) as read,
              redirect_stdout(io.StringIO()) as output):
            deliveries = broadcast.broadcast("natedev", {
                broadcast.Showrunners(): "Runner update",
                broadcast.UnitDirectors(): "Director update",
            })
            self.assertTrue(broadcast.report(deliveries))

        read.assert_called_once_with(os.environ, roster.ThisMachine(), membership=None)
        self.assertCountEqual([command[1] for command in self.sends()], ["session:id-hana", "session:id-trunk"])
        calls = self.ssh_calls()
        self.assertEqual(len(calls), 1)
        remote = shlex.split(calls[0][-1])
        self.assertEqual(remote[remote.index("--here"):],
                         ["--here", "--from", "natedev", "--showrunners", "Runner update",
                          "--all-units", "Director update"])
        self.assertIn("mac: showrunner [session:peer-runner] - sent", output.getvalue())
        self.assertIn("mac: unit director [session:peer-director] - sent", output.getvalue())

    def test_here_never_runs_ssh_and_every_recipient_send_stays_here(self) -> None:
        result, output, errors = self.run_main("--all", "stop")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(self.ssh_calls(), [])
        self.assertTrue(self.sends())
        self.assertTrue(all("--here" in command for command in self.sends()))
        self.assertFalse(any("--announcement" in command for command in self.sends()))

    def test_both_machines_deliver_each_selected_recipient_once_and_name_both_in_the_closing_line(self) -> None:
        producer = str(uuid4())
        self.rows.append(entry("bob", f"session:{producer}"))
        self.peer_rows = [replace(entry("Mac Claude", "session:mac-claude"), machine="mac"),
                          replace(entry("Mac Codex", "codex:mac-thread", kind="codex"), machine="mac")]
        result, output, errors = self.run_main("--announcement", "--all", "all", "--agents", "agents", here=False,
                                              STAFF_FILE=self.producer_staff_file({"bob": producer}))
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(len(self.sends()), 6)
        peer = self.peer_sends()
        self.assertCountEqual([command[1] for command in peer], ["session:mac-claude", "codex:mac-thread"])
        self.assertTrue(all("--here" in command for command in peer))
        for machine, commands in (("local", self.sends()), ("peer", peer)):
            with self.subTest(machine=machine):
                self.assertTrue(all("--announcement" in command for command in commands))
        self.assertTrue(all(command[command.index("--text") + 1].startswith("agents\n\n") for command in peer))
        self.assertEqual(output.splitlines(), [
            "Producers", "  bob - sent", "Showrunners", "  hana - sent", "Unit directors", "  trunk - sent",
            "Workers", "  fps-impl - sent", "Sessions", "  ups - sent", "  Codex window - sent",
            "mac", "  mac: 2 sessions - sent", "Sent to 8 sessions.",
        ])
        self.assertTrue(all("fixture and mac" in text for text in self.sent_texts().values()))
        for target, runner_machine in (("hana", "fixture"), ("session:id-hana", "mac")):
            with self.subTest(production=target, runner_machine=runner_machine):
                case = BroadcastTests("runTest")
                case.setUp()
                try:
                    runner = case.rows[0]
                    case.rows.append(entry("foreign unit", "session:foreign-unit", role="unit director",
                        showrunner=roster.UnderShowrunner("show", "other", "session:id-natedev"),
                        director=roster.DirectsUnit("foreign")))
                    case.peer_rows = [
                        replace(entry("fps", "session:peer-fps", role="unit director",
                            showrunner=roster.UnderShowrunner("show", "hana", "session:id-hana"),
                            director=roster.DirectsUnit("fps")), machine="mac"),
                        replace(entry("foreign unit", "session:peer-foreign", role="unit director",
                            showrunner=roster.UnderShowrunner("show", "other", "session:id-natedev"),
                            director=roster.DirectsUnit("foreign")), machine="mac"),
                        replace(case.rows[4], machine="mac"),
                    ]
                    if runner_machine == "mac":
                        case.rows.remove(runner)
                        case.peer_rows.append(replace(runner, machine="mac"))
                    result, output, errors = case.run_main("--production", target, "--units", "production rule", here=False)
                    self.assertEqual((result, errors), (0, ""), output)
                    self.assertEqual([command[1] for command in case.sends()], ["session:id-trunk"])
                    self.assertEqual([command[1] for command in case.peer_sends()], ["session:peer-fps"])
                    for command in case.sends() + case.peer_sends():
                        text = command[command.index("--text") + 1]
                        self.assertTrue(text.startswith("production rule\n\n"))
                        self.assertIn("unit directors of show", text)
                        self.assertIn("fixture and mac", text)
                    self.assertIn("unit directors of show", output.splitlines()[-1])
                finally:
                    case.doCleanups()
        self.assertEqual(len(self.ssh_calls()), 1)

        with self.subTest(production="warnings only"):
            case = BroadcastTests("runTest")
            case.setUp()
            try:
                case.warnings = ["local account attribution unavailable"]
                case.peer_warnings = ["peer account attribution unavailable"]
                case.peer_rows = [replace(case.rows[2], machine="mac", name="fps",
                                         session=roster.ClaudeSession("peer-fps"),
                                         reach=roster.Messageable("session:peer-fps"))]
                result, output, errors = case.run_main("--production", "hana", "--units", "rule", here=False)
                self.assertEqual(result, 0, output + errors)
                self.assertEqual([command[1] for command in case.sends()], ["session:id-trunk"])
                self.assertEqual([command[1] for command in case.peer_sends()], ["session:peer-fps"])
                self.assertIn("warning: local account attribution unavailable", errors)
                self.assertIn("warning: mac: peer account attribution unavailable", errors)
                self.assertNotIn("NOT sent", output)
            finally:
                case.doCleanups()

    def test_remote_run_clears_sender_identities_and_leaves_every_peer_row_in(self) -> None:
        self.peer_rows = [replace(entry("same id", "session:id-natedev"), machine="mac"),
                          replace(entry("same thread", "codex:thread-worker", kind="codex",
                                        thread=roster.CodexThread("thread-worker")), machine="mac")]
        result, output, errors = self.run_main("--all", "all", here=False,
                                              CODEX_THREAD_ID="thread-worker", CLAUDE_CODE_SESSION_ID="id-natedev")
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(len(self.peer_sends()), 2)
        command = self.ssh_calls()[0][-1]
        self.assertIn("-u CODEX_THREAD_ID", command)
        self.assertIn("-u CLAUDE_CODE_SESSION_ID", command)

    def test_unreachable_peer_prints_one_failed_machine_line_while_local_sends_continue(self) -> None:
        unavailable_state = self.root / "unavailable-state"
        _ = unavailable_state.write_text("A file cannot hold a state directory.\n")
        for flags, summary in (((), []), (("--announcement",), [broadcast.NOT_REACHED_SUMMARY + "mac (ssh: connection refused)"])):
            with self.subTest(flags=flags):
                for path in self.root.glob("send-*.json"):
                    path.unlink()
                result, output, errors = self.run_main(*flags, "--all", "all", here=False, SSH_FAIL="1",
                                                       XDG_STATE_HOME=str(unavailable_state))
                self.assertEqual(result, 1, errors)
                self.assertEqual(len(self.sends()), 5)
                self.assertNotIn(broadcast.RETRY_LINE, output)
                self.assertEqual(len([line for line in output.splitlines() if "mac:" in line and "NOT sent" in line]), 1)
                self.assertEqual([line for line in output.splitlines() if line.startswith(broadcast.NOT_REACHED_SUMMARY)],
                                 summary)

    def test_a_broadcast_that_fails_on_the_mac_or_gives_no_exit_code_reports_the_mac(self) -> None:
        self.peer_rows = [replace(entry("Mac Claude", "session:mac-id"), machine="mac")]
        for peer_exit, expected, reason in (("0", 0, ""), ("4", 1, "NOT sent: exit 4"),
                                      ("", 1, f"NOT sent: {peer_reach.NO_EXIT_CODE}")):
            with self.subTest(peer_exit=peer_exit), hidden_exit_codes():
                result, output, errors = self.run_main("--all", "all", here=False, SSH_PEER_EXIT=peer_exit)
                self.assertEqual(result, expected, output + errors)
                self.assertIn(reason, output)
                self.assertNotIn("peer_exit=", output + errors)

    def test_recording_sender_is_forwarded_only_when_selected_in_the_environment(self) -> None:
        for selected in (True, False):
            with self.subTest(selected=selected):
                if not selected:
                    _ = os.environ.pop("BROADCAST_SEND")
                result, output, errors = self.run_main("--all", "all", here=False)
                self.assertEqual((result, errors), (0, ""), output)
                command = self.ssh_calls()[-1][-1]
                self.assertEqual("BROADCAST_SEND=" in command, selected)
                if selected:
                    self.assertIn(str(self.root / "send.py"), command)
        self.assertEqual(len(self.ssh_calls()), 2)

    def test_legacy_broadcast_uses_the_base_peer_command_without_a_delivery_id(self) -> None:
        self.peer_rows = [replace(entry("peer-runner", "session:peer-runner", role="showrunner"), machine="mac")]
        result, output, errors = self.run_main("--showrunners", "Finish this work", here=False)
        self.assertEqual((result, errors), (0, ""), output)
        call, = self.ssh_calls()
        self.assertEqual(call[:5], [*peer_reach.ssh_options(), "mac"])
        command = shlex.split(call[-1])
        self.assertRegex(command.pop(5), r"^BROADCAST_NOTICE_ID=[a-f0-9]{32}$")
        self.assertEqual(command, [
            "env", "-u", "CODEX_THREAD_ID", "-u", "CLAUDE_CODE_SESSION_ID",
            f"BROADCAST_SEND={self.root / 'send.py'}", "BROADCAST_CLOSING_MACHINES=fixture and mac",
            "$HOME/.claude/scripts/lib/py", "$HOME/.claude/scripts/production/broadcast.py",
            "--here", "--from", "natedev", "--showrunners", "Finish this work",
        ])
        sent, = self.peer_sends()
        self.assertEqual(sent[:2], ["--to", "session:peer-runner"])
        self.assertNotIn("--delivery-id", sent)

    def test_each_machine_names_its_own_empty_groups(self) -> None:
        self.rows = []
        self.peer_rows = []
        result, output, errors = self.run_main("--showrunners", "all", here=False)
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual([line for line in output.splitlines() if "none on this machine" in line], [
            "showrunners - none on this machine", "mac: showrunners - none on this machine",
        ])
        self.assertEqual(self.sends() + self.peer_sends(), [])

    def test_of_a_local_director_is_resolved_before_delivery_and_never_replayed_on_peer(self) -> None:
        result, output, errors = self.run_main("--of", "trunk", "--workers", "finish", here=False)
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(set(self.sent_texts()), {"worker:run-a/fps-impl"})
        self.assertEqual(self.peer_sends(), [])
        self.assertTrue(self.ssh_calls())
        self.assertTrue(all("roster.py" in call[-1] for call in self.ssh_calls()))

    def test_of_a_peer_director_uses_its_resolved_identity_and_only_its_machine(self) -> None:
        director = replace(entry("peer director", "session:peer-director", role="unit director",
                                 director=roster.DirectsUnit("peer")), machine="mac",
                           reach=roster.CannotReceiveMessages("no messaging socket"))
        worker = replace(entry("impl", "worker:peer/impl", kind="codex", role="worker",
                               director=roster.UnderDirector("peer", "peer director", "session:peer-director")), machine="mac")
        self.peer_rows = [director, worker]
        result, output, errors = self.run_main("--of", "peer director", "--workers", "finish", here=False)
        self.assertEqual((result, errors), (0, ""), output)
        self.assertEqual(self.sends(), [])
        self.assertEqual([command[1] for command in self.peer_sends()], ["worker:peer/impl"])
        forwarded = next(shlex.split(call[-1]) for call in self.ssh_calls() if "broadcast.py" in call[-1])
        self.assertEqual(forwarded[forwarded.index("--of") + 1], "session:peer-director")
        self.assertIn("--here", forwarded)

    def test_of_a_name_shared_across_machines_refuses_before_any_delivery(self) -> None:
        self.peer_rows = [replace(entry("trunk", "session:peer-trunk", role="unit director",
                                       director=roster.DirectsUnit("peer")), machine="mac")]
        result, output, errors = self.run_main("--all", "all", "--of", "trunk", "--workers", "finish", here=False)
        self.assertEqual(result, 2, output + errors)
        self.assertIn("session:id-trunk", errors)
        self.assertIn("session:peer-trunk", errors)
        self.assertEqual(self.sends() + self.peer_sends(), [])
        self.assertTrue(all("roster.py" in call[-1] for call in self.ssh_calls()))
        with self.subTest(scope="production"):
            self.peer_rows.append(replace(entry("hana", "session:peer-hana", role="showrunner",
                                               showrunner=roster.RunsProduction("peer")), machine="mac"))
            result, output, errors = self.run_main("--all", "all", "--production", "hana", "--units", "finish", here=False)
            self.assertEqual(result, 2, output + errors)
            self.assertIn("matches more than one showrunner", errors)
            self.assertIn("session:id-hana", errors)
            self.assertIn("session:peer-hana", errors)
            self.assertEqual(self.sends() + self.peer_sends(), [])

    def test_production_refuses_before_delivery_when_a_session_record_list_is_unreadable(self) -> None:
        for scope, target, here, local_problems, peer_problems in (
            ("--production", "hana", False, ["Claude session records: cannot list /local/sessions"], []),
            ("--production", "hana", False, [], ["Claude session records: cannot list /peer/sessions"]),
            ("--resolved-production", json.dumps(["session:id-hana", "show"]), True,
             ["Claude session records: cannot list /peer/sessions"], []),
        ):
            with self.subTest(scope=scope, local=local_problems, peer=peer_problems):
                case = BroadcastTests("runTest")
                case.setUp()
                try:
                    case.problems = local_problems
                    case.peer_problems = peer_problems
                    result, output, errors = case.run_main(
                        "--all", "all", scope, target, "--units", "finish", here=here)
                    self.assertEqual(result, 1, output + errors)
                    self.assertEqual(case.sends() + case.peer_sends(), [])
                    failed = [line for line in output.splitlines() if "NOT sent" in line]
                    self.assertEqual(len(failed), 1, output)
                    self.assertIn((local_problems or peer_problems)[0], failed[0])
                    self.assertTrue(all("roster.py" in call[-1] for call in case.ssh_calls()))
                finally:
                    case.doCleanups()

    def test_production_sends_when_unreadable_records_clear_on_the_second_read(self) -> None:
        self.problems = [roster.UnreadableSessionRecordProblem("Claude session records: cannot read /local/1.json")]
        self.peer_problems = [roster.UnreadableSessionRecordProblem("Claude session records: cannot read /peer/2.json")]
        self.peer_rows = [replace(self.rows[2], machine="mac", name="fps",
                                  session=roster.ClaudeSession("peer-fps"),
                                  reach=roster.Messageable("session:peer-fps"))]
        recovered = entry("recovered", "session:recovered", role="unit director",
                          showrunner=self.rows[2].showrunner, director=roster.DirectsUnit("recovered"))
        retry_policy = replace(sessions.retry_policy(), registry_delay_seconds=0.37)

        def clear_unreadable_records(_seconds: float) -> None:
            self.problems.clear()
            self.rows = [*self.rows, recovered]
            os.environ["SSH_SNAPSHOT"] = roster.RosterSnapshot(roster.Roster(self.peer_rows, [])).encode()

        retry_delay = Mock(side_effect=clear_unreadable_records)
        with (patch.object(sessions, "retry_policy", return_value=retry_policy),
              patch.object(broadcast, "time", wraps=time, sleep=retry_delay)):
            result, output, errors = self.run_main("--production", "hana", "--units", "rule",
                                                   here=False, roster_reads=2)

        retry_delay.assert_called_once_with(retry_policy.registry_delay_seconds)
        self.assertEqual((result, errors), (0, ""), output)
        self.assertCountEqual([command[1] for command in self.sends()], ["session:id-trunk", "session:recovered"])
        self.assertEqual([command[1] for command in self.peer_sends()], ["session:peer-fps"])
        self.assertEqual(sum("roster.py" in call[-1] for call in self.ssh_calls()), 2)

    def test_production_announcement_keeps_local_delivery_when_the_peer_is_not_reached(self) -> None:
        runner = staff.StaffRow(staff.StaffId("runner"), "showrunner", "hana", staff.StaffRoot(),
                                current_session=staff.StaffId("id-hana"))
        local = staff.StaffRow(staff.StaffId("local-unit"), "unit", "trunk", staff.ReportsTo(runner.id),
                               current_session=staff.StaffId("id-trunk"))
        peer = staff.StaffRow(staff.StaffId("peer-unit"), "unit", "fps", staff.ReportsTo(runner.id),
                              current_session=staff.StaffId("peer-fps"),
                              ownership=staff.RecordedOwnership(1, "claude", "mac"))
        reason = "ssh: connection refused"
        for units, failure in (
            ((local, peer), f"mac: fps [session:peer-fps] ({reason})"),
            ((local,), f"mac ({reason})"),
        ):
            with self.subTest(failure=failure), patch.object(
                    staff, "snapshot", return_value=staff.StaffSnapshot((runner, *units))):
                result, output, errors = self.run_main("--announcement", "--production", "hana", "--units", "rule",
                                                       here=False, SSH_FAIL="1")
                self.assertEqual(result, 1, output + errors)
                self.assertIn("  trunk - sent", output.splitlines())
                self.assertIn(broadcast.NOT_REACHED_SUMMARY + failure, output.splitlines())
                self.assertIn(f"broadcast: roster: mac: not reached: {reason}", errors.splitlines())
        self.assertEqual([command[1] for command in self.sends()], ["session:id-trunk"] * 2)
        self.assertEqual(self.peer_sends(), [])
        self.assertEqual(len(self.ssh_calls()), 2)
        self.assertTrue(all("roster.py" in call[-1] for call in self.ssh_calls()))

    def test_production_send_reaches_local_units_when_the_peer_is_not_reached(self) -> None:
        runner = staff.StaffRow(staff.StaffId("runner"), "showrunner", "hana", staff.StaffRoot(),
                                current_session=staff.StaffId("id-hana"))
        local = staff.StaffRow(staff.StaffId("local-unit"), "unit", "trunk", staff.ReportsTo(runner.id),
                               current_session=staff.StaffId("id-trunk"))
        peer = staff.StaffRow(staff.StaffId("peer-unit"), "unit", "fps", staff.ReportsTo(runner.id),
                              current_session=staff.StaffId("peer-fps"),
                              ownership=staff.RecordedOwnership(1, "claude", "mac"))
        reason = "ssh: connection refused"
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((runner, local, peer))):
            result, output, errors = self.run_main("--production", "hana", "--units", "rule", here=False, SSH_FAIL="1")
        self.assertEqual(result, 1, output + errors)
        self.assertEqual([command[1] for command in self.sends()], ["session:id-trunk"], output + errors)
        self.assertEqual(self.peer_sends(), [])
        self.assertIn(reason, output)

    def test_of_resolves_the_unit_from_staff_when_the_peer_is_not_reached(self) -> None:
        runner = staff.StaffRow(staff.StaffId("runner"), "showrunner", "hana", staff.StaffRoot(),
                                current_session=staff.StaffId("id-hana"))
        local = staff.StaffRow(staff.StaffId("local-unit"), "unit", "trunk", staff.ReportsTo(runner.id),
                               current_session=staff.StaffId("id-trunk"))
        peer = staff.StaffRow(staff.StaffId("peer-unit"), "unit", "fps", staff.ReportsTo(runner.id),
                              current_session=staff.StaffId("peer-fps"),
                              ownership=staff.RecordedOwnership(1, "claude", "mac"))
        reason = "ssh: connection refused"
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((runner, local, peer))):
            with self.subTest(unit="local"):
                result, output, errors = self.run_main("--of", "trunk", "--workers", "finish", here=False, SSH_FAIL="1")
                self.assertEqual(result, 1, output + errors)
                self.assertEqual([command[1] for command in self.sends()], ["worker:run-a/fps-impl"], output + errors)
                self.assertIn(reason, output)
            with self.subTest(unit="peer"):
                result, output, errors = self.run_main("--of", "fps", "--workers", "finish", here=False, SSH_FAIL="1")
                self.assertEqual(result, 1, output + errors)
                self.assertEqual([command[1] for command in self.sends()], ["worker:run-a/fps-impl"], output + errors)
                self.assertIn(reason, output)
        self.assertEqual(self.peer_sends(), [])
        self.assertTrue(all("roster.py" in call[-1] for call in self.ssh_calls()))

    def test_a_lost_connection_after_a_connect_failure_starts_no_second_ssh(self) -> None:
        self.peer_rows = [replace(entry("peer runner", "session:peer-runner", role="showrunner"), machine="mac")]
        record = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = cast(object, self.enterContext(patch.object(peer_reach, "_record_folder", return_value=record)))
        reason = "ssh: connect to host mac port 22: Connection timed out"
        run_process = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)
        deliveries: list[list[str]] = []

        def run(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            if command[0] == "ssh" and "/production/broadcast.py" in command[-1]:
                deliveries.append(command)
                return subprocess.CompletedProcess(command, 255, "", f"{reason}\n")
            return run_process(command, **options)

        with patch.object(subprocess, "run", side_effect=run):
            result, output, errors = self.run_main("--showrunners", "Finish this work", here=False)
        self.assertEqual(result, 1, output + errors)
        self.assertIn("Connection timed out", output)
        self.assertEqual(len(deliveries), 1, deliveries)
        self.assertEqual(self.peer_sends(), [])

    def test_production_resolves_the_unreached_showrunner_address_from_staff(self) -> None:
        runner = staff.StaffRow(staff.StaffId("runner"), "showrunner", "hana", staff.StaffRoot(),
                                current_session=staff.StaffId("id-hana"),
                                ownership=staff.RecordedOwnership(1, "claude", "mac"))
        local = staff.StaffRow(staff.StaffId("local-unit"), "unit", "trunk", staff.ReportsTo(runner.id),
                               current_session=staff.StaffId("id-trunk"))
        peer = staff.StaffRow(staff.StaffId("peer-unit"), "unit", "fps", staff.ReportsTo(runner.id),
                              current_session=staff.StaffId("peer-fps"),
                              ownership=staff.RecordedOwnership(1, "claude", "mac"))
        del self.rows[0]
        self.rows[1] = replace(self.rows[1], showrunner=roster.ProductionWithoutRunningShowrunner("hana"))
        reason = "ssh: connection refused"
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot((runner, local, peer))):
            result, output, errors = self.run_main("--announcement", "--production", "session:id-hana", "--units", "rule",
                                                   here=False, SSH_FAIL="1")
        self.assertEqual(result, 1, output + errors)
        self.assertEqual([command[1] for command in self.sends()], ["session:id-trunk"], output + errors)
        self.assertEqual(self.peer_sends(), [])
        self.assertIn(f"{broadcast.NOT_REACHED_SUMMARY}mac: fps [session:peer-fps] ({reason})", output.splitlines())
        self.assertEqual(errors, f"broadcast: roster: mac: not reached: {reason}\n")

    def test_production_keeps_local_delivery_when_only_the_peer_cannot_read_staff(self) -> None:
        self.use_fixture_peer_roster()
        self.peer_rows = [replace(self.rows[2], machine="mac", name="fps", director=roster.DirectsUnit("fps"),
                                  session=roster.ClaudeSession("peer-fps"),
                                  reach=roster.Messageable("session:peer-fps"))]
        unreadable = roster.RosterSnapshot(roster.Roster([], ["staff membership: natedev not reached"])).encode()

        result, output, errors = self.run_main(
            "--production", "hana", "--units", "rule", here=False, SSH_DELIVERY_SNAPSHOT=unreadable,
            KEPT_FOR="session:id-trunk")

        self.assertEqual(result, 1, output + errors)
        self.assertEqual([command[1] for command in self.sends()], ["session:id-trunk"])
        self.assertEqual(self.peer_sends(), [])
        self.assertIn("mac: show · fps · unit director [session:peer-fps] - NOT sent: staff membership", output)
        self.assertIn("0 sent, 1 kept for later delivery", output)

        result, output, errors = self.run_main(
            "--announcement", "--production", "hana", "--units", "rule", here=False,
            SSH_DELIVERY_SNAPSHOT=unreadable,
        )

        self.assertEqual(result, 1, output + errors)
        self.assertEqual([command[1] for command in self.sends()], ["session:id-trunk"] * 2)
        self.assertEqual(self.peer_sends(), [])
        label = "mac: show · fps · unit director [session:peer-fps]"
        reason = "staff membership: natedev not reached"
        self.assertIn(f"  {label} - not reached: {reason}", output.splitlines())
        self.assertIn(f"{broadcast.NOT_REACHED_SUMMARY}{label} ({reason})", output.splitlines())
        self.assertTrue(output.endswith("Sent to 1 sessions.\n"), output)

    def test_production_attributes_all_staff_failure_formats_to_the_peer(self) -> None:
        self.peer_rows = [replace(self.rows[2], machine="mac", name="fps", director=roster.DirectsUnit("fps"),
                                  session=roster.ClaudeSession("peer-fps"),
                                  reach=roster.Messageable("session:peer-fps"))]
        label = "mac: show · fps · unit director [session:peer-fps]"
        reason = "staff membership: natedev not reached"
        for prefix in ("", "fixture: ", "mac: "):
            for flags in ((), ("--announcement",)):
                with self.subTest(prefix=prefix, flags=flags):
                    result, output, errors = self.run_main(
                        *flags, "--production", "hana", "--units", "rule", here=False,
                        SSH_LEGACY_STAFF_FAILURE=f"{prefix}NOT sent: {reason}",
                    )
                    self.assertEqual((result, errors), (1, ""), output)
                    if flags:
                        self.assertIn(f"  {label} - not reached: {reason}", output.splitlines())
                        self.assertIn(f"{broadcast.NOT_REACHED_SUMMARY}{label} ({reason})", output.splitlines())
                        self.assertTrue(output.endswith("Sent to 1 sessions.\n"), output)
                    else:
                        self.assertIn(f"{label} - NOT sent: {reason}", output.splitlines())
                    self.assertNotIn("mac: fixture: NOT sent", output)
        self.assertEqual([command[1] for command in self.sends()], ["session:id-trunk"] * 6)
        self.assertEqual(self.peer_sends(), [])

    def test_production_uses_staff_to_name_units_missing_from_the_peer_roster(self) -> None:
        owner = staff.StaffRow(staff.StaffId("runner"), "showrunner", "hana", staff.StaffRoot(),
                               current_session=staff.StaffId("id-hana"))
        unit = staff.StaffRow(staff.StaffId("unit"), "unit", "fps", staff.ReportsTo(owner.id),
                              current_session=staff.StaffId("peer-fps"),
                              ownership=staff.RecordedOwnership(1, "claude", "mac"))
        local_unit = staff.StaffRow(staff.StaffId("local-unit"), "unit", "trunk", staff.ReportsTo(owner.id),
                                    current_session=staff.StaffId("id-trunk"))
        self.peer_problems = ["staff membership: natedev not reached"]
        with patch.object(staff, "initial_snapshot", return_value=staff.StaffSnapshot((owner, unit, local_unit))):
            result, output, errors = self.run_main("--production", "hana", "--units", "rule", here=False)
        self.assertEqual(result, 1, output + errors)
        self.assertEqual([command[1] for command in self.sends()], ["session:id-trunk"])
        self.assertEqual(self.peer_sends(), [])
        self.assertIn("mac: fps [session:", output)
        self.assertIn(" - NOT sent: staff membership: natedev not reached", output)

    def test_production_peer_resolves_name_when_initiator_cannot_read_staff(self) -> None:
        self.use_fixture_peer_roster()
        document = self.root / "hana.md"
        _ = document.write_text("- **Merge branch:** main\n", encoding="utf-8")
        owner = staff.StaffRow(staff.native_id(str(uuid4())), "showrunner", "hana", staff.StaffRoot(),
                               current_session=staff.native_id(str(uuid4())),
                               doc=staff.LiveDoc("fixture", document))
        unit = staff.StaffRow(staff.native_id(str(uuid4())), "unit", "trunk", staff.ReportsTo(owner.id),
                              current_session=staff.native_id(str(uuid4())), unit_type=staff.UnitDetails("direct"),
                              worktree=staff.PresentWorktree("fixture", self.root / "trunk"))
        peer_unit = replace(unit, id=staff.native_id(str(uuid4())), name="fps",
                            current_session=staff.native_id(str(uuid4())),
                            worktree=staff.PresentWorktree("mac", self.root / "fps"))
        other_doc = self.root / "other.md"
        _ = other_doc.write_text("- **Merge branch:** main\n", encoding="utf-8")
        other_owner = replace(owner, id=staff.native_id(str(uuid4())), name="other",
                              current_session=staff.native_id(str(uuid4())), doc=staff.LiveDoc("fixture", other_doc))
        other_unit = replace(peer_unit, id=staff.native_id(str(uuid4())), name="other-unit",
                             current_session=staff.native_id(str(uuid4())), parent=staff.ReportsTo(other_owner.id),
                             worktree=staff.PresentWorktree("mac", self.root / "other-unit"))
        peer_staff = self.root / "peer-staff.json"
        membership = staff.StaffSnapshot((owner, unit, peer_unit, other_owner, other_unit))
        _ = peer_staff.write_text(membership.encode(), encoding="utf-8")
        peer_address = f"session:{peer_unit.current_session}"
        registry = Path(os.environ["NOTIFIER_SESSIONS_DIR"])
        registry.mkdir()
        sockets = Path(self.enterContext(short_socket_directory()))
        for member in (peer_unit, other_unit):
            listener = self.enterContext(socket.socket(socket.AF_UNIX))
            address = str(sockets / member.name)
            listener.bind(address)
            _ = (registry / f"{member.name}.json").write_text(json.dumps({
                "sessionId": member.current_session, "name": member.name, "pid": os.getpid(),
                "messagingSocketPath": address, "updatedAt": 1, "cwd": str(self.root), "entrypoint": "cli",
            }), encoding="utf-8")
        with (patch.object(roster, "machine_name", return_value="mac"),
              patch.object(remote, "local_machine", return_value="mac"),
              patch.object(process_table, "snapshot", return_value={}),
              patch.object(herdr, "live_sessions", return_value=[]),
              patch.object(codex_daemon, "read_daemons", return_value=[]),
              session_staff.supplied_production_facts(session_staff.ProductionDocumentFacts("fixture", {
                  f"file:{path}": ("value", path.read_text(encoding="utf-8")) for path in (document, other_doc)
              }))):
            observed = roster.roster(os.environ, roster.ThisMachine(),
                                     membership=staff.StaffSnapshot.decode(peer_staff.read_text(encoding="utf-8")))
        self.assertEqual(observed.diagnostics, [])
        self.assertEqual({row.name: row.showrunner for row in observed.entries}, {
            "fps": roster.ProductionWithoutRunningShowrunner("hana"),
            "other-unit": roster.ProductionWithoutRunningShowrunner("other"),
        })
        self.peer_rows = observed.entries

        cases: tuple[tuple[tuple[str, ...], str], ...] = (((), "NOT sent"), (("--announcement",), "not reached"))
        for count, (flags, outcome) in enumerate(cases, start=1):
            with self.subTest(outcome=outcome), patch.object(
                    staff, "snapshot", side_effect=staff.StaffUnreadable("fixture read failed")):
                result, output, errors = self.run_main(*flags, "--production", "hana", "--units", "rule", here=False,
                                                       roster_reads=0, STAFF_FILE=str(peer_staff))
                self.assertEqual(result, 1, output + errors)
                self.assertEqual([command[1] for command in self.peer_sends()], [peer_address] * count, output + errors)
                self.assertEqual(self.sends(), [])
                label = f"trunk [session:{unit.current_session}]"
                reason = "staff membership: fixture read failed"
                if flags:
                    self.assertIn(f"  fixture: {label} - {outcome}: {reason}", output.splitlines())
                    self.assertIn(f"{broadcast.NOT_REACHED_SUMMARY}fixture: {label} ({reason})", output.splitlines())
                    self.assertTrue(output.endswith("Sent to 1 sessions.\n"), output)
                else:
                    self.assertIn(f"fixture: {label} - {outcome}: {reason}", output.splitlines())
                self.assertEqual(sum("fixture read failed" in line for line in output.splitlines()
                                     if not line.startswith(broadcast.NOT_REACHED_SUMMARY)), 1)

    def test_production_sends_nothing_when_a_record_stays_unreadable(self) -> None:
        problem = roster.UnreadableSessionRecordProblem("Claude session records: cannot read /peer/2.json")
        self.peer_problems = [problem]

        retry_delay = Mock(return_value=None)
        with patch.object(broadcast, "time", wraps=time, sleep=retry_delay):
            result, output, errors = self.run_main("--production", "hana", "--units", "rule",
                                                   here=False, roster_reads=2)

        retry_delay.assert_called_once_with(sessions.retry_policy().registry_delay_seconds)
        self.assertEqual(result, 1, output + errors)
        self.assertIn(f"NOT sent: mac: {problem}", output)
        self.assertEqual(self.sends() + self.peer_sends(), [])
        self.assertEqual(len(self.ssh_calls()), 2)
        self.assertTrue(all("roster.py" in call[-1] for call in self.ssh_calls()))

    def test_production_sends_nothing_without_a_retry_for_other_problems(self) -> None:
        self.problems = [roster.UnreadableSessionRecordProblem("Claude session records: cannot read /local/1.json")]
        self.peer_problems = ["Claude session records: cannot read /peer/2.json"]

        retry_delay = Mock(return_value=None)
        with patch.object(broadcast, "time", wraps=time, sleep=retry_delay):
            result, output, errors = self.run_main("--all", "all", "--production", "hana", "--units", "rule",
                                                   here=False)

        retry_delay.assert_not_called()
        self.assertEqual(result, 1, output + errors)
        self.assertIn("NOT sent:", output)
        self.assertIn(f"mac: {self.peer_problems[0]}", errors)
        self.assertEqual(self.sends() + self.peer_sends(), [])
        self.assertEqual(len(self.ssh_calls()), 1)
        self.assertIn("roster.py", self.ssh_calls()[0][-1])

    def test_announcement_counts_inactive_workers_on_both_machines(self) -> None:
        worker = entry("running", "worker:run/running", role="worker")
        stopped = replace(entry("stopped", "session:stopped", role="worker"), status="stopped; pane w1:p2",
                          reach=roster.CannotReceiveMessages("stopped; pane w1:p2"))
        waiting = replace(entry("waiting", "", role="worker"), status="between turns",
                          reach=roster.CannotReceiveMessages("between turns"))
        blind = replace(entry("blind", "session:blind", role="worker"), status="running",
                        reach=roster.CannotReceiveMessages("blind reviewer"))
        self.rows = [worker, stopped, blind]
        self.peer_rows = [replace(row, machine="mac") for row in (waiting,)]
        code, output, errors = self.run_main("--announcement", "--all", "Update", here=False, terminal=True)
        self.assertEqual((code, errors), (0, ""), output)
        self.assertEqual(set(self.sent_texts()), {"worker:run/running"})
        self.assertEqual(self.peer_sends(), [])
        self.assertEqual([line for line in output.splitlines() if "not sent" in line],
                         ["\033[90m3 sessions not sent (no error)\033[0m"])
        self.assertNotIn("Sessions not reached", output)
        for row in (stopped, blind, waiting):
            self.assertNotIn(row.name, output)

    def test_announcement_reports_workers_with_uncertain_roster_evidence(self) -> None:
        unknown = "unknown; pane w1:p3: process evidence is unavailable"
        incomplete = "incomplete: pane evidence is incomplete"
        self.rows = [entry("running", "worker:run/running", role="worker"),
                     replace(entry("local worker", "", role="worker"), status=unknown,
                             reach=roster.CannotReceiveMessages(unknown))]
        self.peer_rows = [replace(entry("peer worker", "", role="worker"), machine="mac", status=incomplete,
                                  reach=roster.CannotReceiveMessages(incomplete))]
        code, output, errors = self.run_main("--announcement", "--workers", "Update", here=False)
        self.assertEqual((code, errors), (1, ""), output)
        self.assertEqual(list(self.sent_texts()), ["worker:run/running"])
        self.assertEqual(self.peer_sends(), [])
        self.assertIn(f"  local worker - not reached: {unknown}", output.splitlines())
        self.assertIn(f"  mac: peer worker - not reached: {incomplete}", output.splitlines())
        self.assertEqual(output.splitlines()[-2:], [
            f"Sessions not reached - local worker ({unknown}) | mac: peer worker ({incomplete})",
            "Sent to 1 sessions.",
        ])
        self.assertNotIn("not sent (no error)", output)

    def test_announcement_attempts_an_open_worker_when_agent_status_is_unknown(self) -> None:
        open_worker = replace(entry("open", "worker:run/open", role="worker"), status="unknown; pane w1:p1")
        closed = replace(entry("closed", "worker:run/closed", role="worker"),
                         status="closed", worker_closure=roster.WorkerClosure.CONFIRMED)
        self.rows = [open_worker, closed]
        code, output, errors = self.run_main("--announcement", "--workers", "Update")
        self.assertEqual((code, errors), (0, ""), output)
        self.assertEqual(list(self.sent_texts()), ["worker:run/open"])
        self.assertEqual(output.splitlines(), ["Workers", "  open - sent", "1 session not sent (no error)",
                                              "Sent to 1 sessions."])

    def test_announcement_reports_running_sessions_without_a_route(self) -> None:
        panes = [replace(entry("", "", kind="codex"), pane=HerdrPlace("fixture", pane),
                         reach=roster.CannotReceiveMessages("interactive Codex in a herdr pane"))
                 for pane in ("w1:p3", "w1:p4")]
        owners = [replace(entry(name, f"session:{name}", role="worker"),
                          reach=roster.CannotReceiveMessages(reason))
                  for name, reason in (("fenced", "owner transfer is fenced"),
                                       ("stopped owner", "owner is stopped"),
                                       ("unproved", "incomplete owner proof"))]
        producer_session = str(uuid4())
        named_roles = [replace(row, reach=roster.CannotReceiveMessages("no messaging socket")) for row in (
            entry("runner", "session:runner", role="showrunner"),
            entry("director", "session:director", role="unit director"),
            entry("producer", f"session:{producer_session}"),
        )]
        self.rows = [*panes, entry("", "codex:unnamed", kind="codex"), *owners, *named_roles,
                     entry("addressless", "", role="worker")]
        code, output, errors = self.run_main("--announcement", "--all", "Update",
                                             STAFF_FILE=self.producer_staff_file({"producer": producer_session}))
        self.assertEqual((code, errors), (1, ""), output)
        self.assertEqual(list(self.sent_texts()), ["codex:unnamed"])
        self.assertIn("  codex:unnamed - sent", output.splitlines())
        self.assertIn("3 sessions not sent (no error)", output.splitlines())
        for pane in ("w1:p3", "w1:p4"):
            self.assertNotIn(pane, output)
        for row in (*owners, *named_roles):
            assert isinstance(row.reach, roster.CannotReceiveMessages)
            self.assertIn(f"{row.name} - not reached: {row.reach.reason}", output)
        self.assertNotIn("addressless", output)

    def test_announcement_counts_each_unnamed_blind_reviewer_once(self) -> None:
        reviewer = replace(entry("", "", role="worker"), status="running",
                           reach=roster.CannotReceiveMessages("blind reviewer"),
                           assignment=roster.WorkerAssignment("review", "/fixture/run", "review", "adversary"))
        self.rows = [entry("local", "session:local"), reviewer, replace(reviewer)]
        self.refreshed_rows = list(reversed(self.rows))
        code, output, errors = self.run_main("--announcement", "--all", "Update")
        self.assertEqual((code, errors), (0, ""), output)
        self.assertEqual(set(self.sent_texts()), {"session:local"})
        self.assertIn("2 sessions not sent (no error)", output.splitlines())
        self.assertNotIn("blind reviewer", output)

    def test_announcement_skips_refresh_when_groups_have_no_workers(self) -> None:
        producer = str(uuid4())
        self.rows.append(entry("producer", f"session:{producer}"))
        code, output, errors = self.run_main(
            "--announcement", "--producers", "A", "--showrunners", "B", "--units", "C",
            roster_reads=1, STAFF_FILE=self.producer_staff_file({"producer": producer}))
        self.assertEqual((code, errors), (0, ""), output)
        self.assertEqual(set(self.sent_texts()), {f"session:{producer}", "session:id-hana", "session:id-trunk"})

    def test_announcement_showrunners_and_units_keep_delivery_when_staff_cannot_be_read(self) -> None:
        self.peer_rows = [replace(entry("peer-runner", "session:peer-runner", role="showrunner"), machine="mac"),
                          replace(entry("peer-director", "session:peer-director", role="unit director"), machine="mac")]
        retained = staff.StaffSnapshot(())
        for flag in ("--showrunners", "--units"):
            with (self.subTest(flag=flag),
                  patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("unreadable staff")) as read,
                  patch.object(staff, "local_snapshot", return_value=retained),
                  patch.object(self, "fixture_roster", wraps=self.fixture_roster) as roster_read):
                code, output, errors = self.run_main("--announcement", flag, "Update", here=False)
                self.assertEqual(code, 1, output + errors)
                read.assert_called_once_with()
                self.assertIs(cast(object, roster_read.call_args.kwargs["membership"]), retained)
                self.assertEqual(errors, "broadcast: roster: staff membership: unreadable staff\n")
                self.assertIn("Sessions not reached - fixture (staff membership: unreadable staff)", output.splitlines())
                self.assertEqual(output.splitlines()[-1], "Sent to 2 sessions.")
        self.assertEqual(set(self.sent_texts()), {"session:id-hana", "session:id-trunk"})
        self.assertCountEqual([command[1] for command in self.peer_sends()],
                              ["session:peer-runner", "session:peer-director"])

    def test_announcement_all_reports_local_roster_failure_and_keeps_peer_deliveries(self) -> None:
        self.rows = [entry("local", "session:local"), entry("", "codex:local-thread", kind="codex"), self.rows[1]]
        self.refreshed_rows = [entry("late", "worker:run/late", role="worker")]
        self.peer_rows = [replace(entry(name, f"session:{name}"), machine="mac") for name in ("peer-a", "peer-b")]
        with (patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("unreadable staff")),
              patch.object(staff, "local_snapshot", side_effect=staff.StaffUnreadable("unreadable local staff"))):
            for here, sent, extra in ((True, 3, ()), (False, 5, ("--producers", "Producer update"))):
                with self.subTest(here=here):
                    code, output, errors = self.run_main("--announcement", "--all", "Update", *extra, here=here)
                    self.assertEqual(code, 1, output + errors)
                    self.assertIn("Sessions not reached - fixture (staff membership: unreadable staff)", output.splitlines())
                    self.assertEqual(output.splitlines()[-1], f"Sent to {sent} sessions.")
                    self.assertEqual("producers - NOT sent: staff membership: unreadable staff" in output, bool(extra))
                    self.assertIn("broadcast: roster: staff membership: unreadable staff", errors.splitlines())
        self.assertCountEqual([command[1] for command in self.sends()],
                              ["session:local", "codex:local-thread", "worker:run/late"] * 2)
        self.assertCountEqual([command[1] for command in self.peer_sends()], ["session:peer-a", "session:peer-b"])

    def test_announcement_reports_a_missing_staff_file_and_keeps_delivery(self) -> None:
        self.rows = [entry("local", "session:local")]
        staff_file = self.root / "missing-staff.json"
        with patch.dict(os.environ, {"STAFF_FILE": str(staff_file)}), self.assertRaises(staff.StaffAbsent) as absent:
            _ = staff.snapshot()
        reason = str(absent.exception)
        code, output, errors = self.run_main("--announcement", "--all", "Update",
                                             STAFF_FILE=str(staff_file), SEND_STAFF_ERROR=reason)
        self.assertEqual(code, 1, output + errors)
        self.assertEqual(output.splitlines().count(f"Sessions not reached - fixture (staff membership: {reason})"), 1)
        self.assertIn(f"send.py: staff lookup for 'session:local': {reason}", errors.splitlines())
        self.assertEqual(output.splitlines()[-1], "Sent to 1 sessions.")
        self.assertEqual([command[1] for command in self.sends()], ["session:local"])

    def test_announcement_reports_staff_failure_during_a_successful_send(self) -> None:
        self.rows = [entry("director", "session:director", role="unit director")]
        reason = "cannot read staff record: file missing during send"
        code, output, errors = self.run_main("--announcement", "--units", "Update", SEND_STAFF_ERROR=reason)
        self.assertEqual(code, 1, output + errors)
        self.assertIn(f"Sessions not reached - fixture (staff membership: {reason})", output.splitlines())
        self.assertEqual(errors, f"send.py: staff lookup for 'session:director': {reason}\n")
        self.assertEqual(output.splitlines()[-1], "Sent to 1 sessions.")

    def test_announcement_uses_roster_roles_when_both_staff_reads_fail(self) -> None:
        runner, director = self.rows[0], self.rows[2]
        unknown = entry("unknown", "session:unknown")
        with (patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("unreadable staff")),
              patch.object(staff, "local_snapshot", side_effect=staff.StaffUnreadable("unreadable local staff"))):
            for flag, group, known in (("--showrunners", "showrunners", runner),
                                       ("--units", "unit directors", director)):
                with self.subTest(flag=flag):
                    self.rows = [unknown, known]
                    code, output, errors = self.run_main("--announcement", flag, "Update")
                    self.assertEqual(code, 1, output + errors)
                    self.assertIn("Sent to 1 sessions.", output.splitlines())

                    self.rows = [unknown]
                    code, output, errors = self.run_main("--announcement", flag, "Update")
                    self.assertEqual(code, 1, output + errors)
                    reason = "the roster cannot identify recipients while staff membership is unreadable"
                    self.assertEqual(output.splitlines()[-2],
                                     f"Sessions not reached - {group} ({reason}) | fixture (staff membership: unreadable staff)")
                    self.assertIn("Sent to 0 sessions.", output.splitlines())
        self.assertEqual(set(self.sent_texts()), {"session:id-hana", "session:id-trunk"})

    def test_announcement_reports_blocked_roster_when_a_group_needs_name_resolution(self) -> None:
        for selector, name, group in (("--of", "trunk", "--workers"), ("--production", "hana", "--units")):
            with (self.subTest(selector=selector),
                  patch.object(staff, "snapshot", side_effect=staff.StaffUnreadable("unreadable staff"))):
                code, output, errors = self.run_main("--announcement", selector, name, group, "Update", roster_reads=0)
                self.assertEqual(code, 1, output + errors)
                self.assertEqual([line for line in output.splitlines() if line.startswith(broadcast.NOT_REACHED_SUMMARY)],
                                 ["Sessions not reached - fixture (staff membership: unreadable staff)"])
                self.assertNotIn("producers - NOT sent", output)
        self.assertEqual(self.sends(), [])

    def test_announcement_all_reports_peer_roster_failure_and_keeps_local_deliveries(self) -> None:
        self.rows = [entry("local", "session:local")]
        self.peer_rows = [replace(entry("peer", "session:peer"), machine="mac")]
        staff_file = self.root / "staff.json"
        _ = staff_file.write_text("{", encoding="utf-8")
        with patch.object(staff, "snapshot", return_value=staff.StaffSnapshot(())):
            code, output, errors = self.run_main("--announcement", "--all", "Update", here=False,
                                                 STAFF_FILE=str(staff_file))
        self.assertEqual(code, 1, output + errors)
        self.assertIn("mac: broadcast: roster: staff membership: ", errors)
        self.assertIn("Sessions not reached - mac (staff membership: ", output)
        self.assertEqual(output.splitlines()[-1], "Sent to 2 sessions.")
        self.assertEqual([command[1] for command in self.sends()], ["session:local"])
        self.assertEqual([command[1] for command in self.peer_sends()], ["session:peer"])

    def test_announcement_reaches_workers_that_start_on_either_machine(self) -> None:
        first = entry("first", "worker:run/first", role="worker", kind="codex",
                      thread=roster.CodexThread("first-thread"))
        late = entry("late", "worker:run/late", role="worker")
        waiting = replace(late, status="between turns", reach=roster.CannotReceiveMessages("between turns"))
        peer = replace(entry("peer worker", "worker:mac/first", role="worker"), machine="mac")
        peer_late = replace(entry("peer late", "worker:mac/late", role="worker"), machine="mac")
        self.rows = [first, waiting]
        self.refreshed_rows = [
            replace(first, reach=roster.Messageable("codex:changed-thread"), thread=roster.CodexThread("changed-thread")),
            late, late, entry("new window", "session:new-window"),
        ]
        self.peer_rows = [peer]
        self.refreshed_peer_rows = [peer, peer_late]
        code, output, errors = self.run_main("--announcement", "--all", "All", "--workers", "Workers", here=False,
                                             terminal=True)
        self.assertEqual((code, errors), (0, ""), output)
        self.assertEqual(set(self.sent_texts()), {"worker:run/first", "worker:run/late"})
        self.assertCountEqual([command[1] for command in self.peer_sends()], ["worker:mac/first", "worker:mac/late"])
        self.assertTrue(self.sent_texts()["worker:run/late"].startswith("Workers\n\n"))
        self.assertIn("\033[92m  late - sent (started during the send)\033[0m", output)
        self.assertIn("  mac: 2 sessions - sent", output)
        self.assertNotIn("worker:mac/late", output)
        self.assertNotIn("not sent (no error)", output)
        self.assertEqual(output.splitlines()[-1], "\033[1;92mSent to 4 sessions.\033[0m")

    def test_announcement_retries_a_worker_that_resumes_with_the_same_thread(self) -> None:
        worker = entry("resumed", "worker:run/resumed", role="worker", kind="codex",
                       thread=roster.CodexThread("same-thread"))
        self.rows = [worker]
        code, output, errors = self.run_main("--announcement", "--workers", "Update", FAIL_FIRST_FOR="worker:run/resumed")
        self.assertEqual((code, errors), (0, ""), output)
        self.assertEqual([command[1] for command in self.sends()], ["worker:run/resumed", "worker:run/resumed"])
        self.assertEqual(output.splitlines(), ["Workers", "  resumed - sent (started during the send)", "Sent to 1 sessions."])

    def test_announcement_counts_a_worker_proved_closed_after_a_failed_send(self) -> None:
        address = "worker:run/closed"
        worker = entry("closed", address, role="worker")
        self.rows = [worker]
        self.refreshed_rows = [replace(worker, status="closed", worker_closure=roster.WorkerClosure.CONFIRMED,
                                       reach=roster.CannotReceiveMessages("closed"))]
        code, output, errors = self.run_main("--announcement", "--workers", "Update", FAIL_FIRST_FOR=address)
        self.assertEqual((code, errors), (0, ""), output)
        self.assertEqual([command[1] for command in self.sends()], [address])
        self.assertEqual(output.splitlines(), ["1 session not sent (no error)", "Sent to 0 sessions."])
        code, output, errors = self.run_main("--announcement", "--workers", "Update", UNCONFIRMED_WORKER=address)
        self.assertEqual((code, errors), (1, ""), output)
        self.assertIn("Sessions not reached - closed (failed: worker message delivery unconfirmed:", output)
        self.assertEqual([command[1] for command in self.sends()], [address, address])

    def test_announcement_counts_a_stopped_worker_with_an_open_pane_after_a_failed_send(self) -> None:
        address = "worker:run/impl"
        worker = entry("impl", address, role="worker")
        self.rows = [worker]
        status = "stopped; pane w1:p2"
        self.refreshed_rows = [replace(worker, status=status, reach=roster.CannotReceiveMessages(status))]
        code, output, errors = self.run_main("--announcement", "--workers", "Update", FAIL_FIRST_FOR=address)
        self.assertEqual((code, errors), (0, ""), output)
        self.assertEqual([command[1] for command in self.sends()], [address])
        self.assertEqual(output.splitlines(), ["1 session not sent (no error)", "Sent to 0 sessions."])

    def test_announcement_refresh_sends_to_same_named_workers_in_other_units(self) -> None:
        first = entry("impl", "worker:first/impl", role="worker", director=roster.UnderDirector("first", "", ""))
        second = entry("impl", "worker:second/impl", role="worker", director=roster.UnderDirector("second", "", ""))
        self.rows = [first]
        self.refreshed_rows = [first, second]
        code, output, errors = self.run_main("--announcement", "--workers", "Update")
        self.assertEqual((code, errors), (0, ""), output)
        self.assertCountEqual([command[1] for command in self.sends()], ["worker:first/impl", "worker:second/impl"])
        self.assertIn("  impl - sent (started during the send)", output)

    def test_announcement_does_not_retry_an_unconfirmed_worker_send(self) -> None:
        first = entry("impl", "worker:first/impl", role="worker", director=roster.UnderDirector("first", "", ""))
        second = entry("impl", "worker:second/impl", role="worker", director=roster.UnderDirector("second", "", ""))
        self.rows = [first]
        self.refreshed_rows = [first, second]
        code, output, errors = self.run_main("--announcement", "--workers", "Update",
                                             UNCONFIRMED_WORKER="worker:first/impl")
        self.assertEqual((code, errors), (1, ""), output)
        self.assertCountEqual([command[1] for command in self.sends()], ["worker:first/impl", "worker:second/impl"])
        self.assertIn("Sessions not reached - impl (failed: worker message delivery unconfirmed:", output)
        self.assertIn("Sent to 1 sessions.", output)

    def test_announcement_keeps_deliveries_and_reads_partial_refreshes(self) -> None:
        self.rows = [entry("local", "session:local")]
        self.peer_rows = [replace(entry("remote", "session:remote"), machine="mac")]
        self.refreshed_rows = [entry("late local", "worker:run/late-local", role="worker")]
        self.refreshed_peer_rows = [replace(entry("late remote", "worker:run/late-remote", role="worker"),
                                            machine="mac")]
        self.refresh_problems = ["local registry unreadable"]
        self.peer_refresh_problems = ["peer registry unreadable"]
        code, output, errors = self.run_main("--announcement", "--all", "Update", here=False)
        self.assertEqual(code, 0, output)
        self.assertIn("broadcast: roster: local registry unreadable", errors)
        self.assertIn("mac: broadcast: roster: peer registry unreadable", errors)
        self.assertNotIn("Sessions not reached", output)
        self.assertEqual(output.splitlines()[-1], "Sent to 4 sessions.")
        self.assertEqual(set(self.sent_texts()), {"session:local", "worker:run/late-local"})
        self.assertCountEqual([command[1] for command in self.peer_sends()],
                              ["session:remote", "worker:run/late-remote"])

    def test_announcement_reports_a_staff_failure_on_the_second_read(self) -> None:
        self.rows = [entry("local", "session:local")]
        self.refreshed_rows = [entry("late", "worker:run/late", role="worker")]
        membership = staff.StaffSnapshot(())
        with (patch.object(staff, "snapshot", side_effect=[membership, staff.StaffUnreadable("refresh failed")]),
              patch.object(staff, "local_snapshot", return_value=membership)):
            code, output, errors = self.run_main("--announcement", "--all", "Update")
        self.assertEqual(code, 1, output + errors)
        self.assertIn("Sessions not reached - fixture (staff membership: refresh failed)", output.splitlines())
        self.assertEqual(set(self.sent_texts()), {"session:local", "worker:run/late"})

    def test_announcement_reports_only_the_running_worker_whose_send_fails(self) -> None:
        worker = entry("running", "worker:run/running", role="worker")
        stopped = replace(entry("stopped", "worker:run/stopped", role="worker"), status="stopped",
                          reach=roster.CannotReceiveMessages("stopped"))
        self.rows = [worker, stopped]
        code, output, errors = self.run_main("--announcement", "--workers", "Update", FAILED_FOR="worker:run/running")
        self.assertEqual((code, errors), (1, ""), output)
        self.assertEqual([command[1] for command in self.sends()], ["worker:run/running"])
        self.assertEqual([line for line in output.splitlines() if line.startswith("Sessions not reached")],
                         ["Sessions not reached - running (failed: fixture unavailable)"])
        self.assertIn("1 session not sent (no error)", output)

    def test_broadcast_reports_refusal_advice_for_socketless_nonworkers(self) -> None:
        self.rows = [
            replace(entry("owned", "", role="worker", kind="codex",
                          director=roster.UnderDirector("unit", "director", "session:director")),
                    reach=roster.CannotReceiveMessages("blind reviewer")),
            replace(entry("orphan", "", role="worker", kind="codex"), status="between turns",
                    reach=roster.CannotReceiveMessages("between turns; no unit director is running")),
            replace(entry("Claude", "session:socketless"), reach=roster.CannotReceiveMessages("no messaging socket")),
        ]
        for flags, expected_exit in (([], 0), (["--announcement"], 1)):
            with self.subTest(flags=flags):
                result, output, errors = self.run_main(*flags, "--all", "all")
                self.assertEqual((result, errors), (expected_exit, ""), output)
                if flags:
                    self.assertEqual(output.splitlines(), [
                        "Sessions", "  Claude - not reached: no messaging socket", "2 sessions not sent (no error)",
                        "Sessions not reached - Claude (no messaging socket)", "Sent to 0 sessions.",
                    ])
                else:
                    self.assertEqual(output.splitlines()[:-2], [
                        "session:socketless - no live session: send.py: Claude cannot take messages (no messaging socket);"
                        + " wait for it to open its messaging socket, then read the roster again and send again",
                    ])
                self.assertEqual(self.sends(), [])

    def test_a_recipient_disappearing_after_roster_read_is_never_looked_up_on_peer(self) -> None:
        result, output, errors = self.run_main("--units", "finish", REFUSED="session:id-trunk")
        self.assertEqual(result, 1, errors)
        self.assertIn("show · trunk · unit director [session:id-trunk] - NOT sent", output)
        self.assertEqual(self.ssh_calls(), [])
        self.assertEqual(len(self.sends()), 1)
        self.assertIn("--here", self.sends()[0])

    def test_stopped_directors_selects_held_directors_with_each_parent_first(self) -> None:
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        producer = fixture_member("producer", name="bob")
        runner = fixture_member("showrunner", name="hana")
        _ = fixture_member("showrunner", name="other")
        paused = fixture_member("unit", name="trunk", parent=runner.id)
        exited = fixture_member("unit", name="ups", parent=runner.id)
        _ = fixture_member("unit", name="fps", parent=runner.id)
        for row in (paused, runner, producer):
            _ = staff.pause(str(row.id), "nate paused all work")
        _ = staff.exit(str(exited.id), "nate paused all work")
        names = [row.name for row in broadcast.stopped_directors(staff.initial_snapshot())]
        self.assertEqual(names[:2], ["bob", "hana"])
        self.assertEqual(sorted(names[2:]), ["trunk", "ups"])

    def test_restart_runs_the_agents_resume_path_and_skips_a_row_its_parent_resumed(self) -> None:
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        runner = fixture_member("showrunner", name="hana")
        unit = fixture_member("unit", name="trunk", parent=runner.id)
        _ = staff.pause(str(runner.id), "nate paused all work")
        _ = staff.pause(str(unit.id), "nate paused all work")

        def resume(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
            del options
            # The showrunner resume also resumes its paused unit, as the agents tree resume does.
            _ = staff.set_hold(str(runner.id), staff.Active())
            _ = staff.set_hold(str(unit.id), staff.Active())
            return subprocess.CompletedProcess[str](command, 0, "hana: resumed\n", "")

        with patch.object(subprocess, "run", side_effect=resume) as run:
            restarts = broadcast.restart_stopped_directors()
        self.assertEqual(restarts, [broadcast.DirectorRestart("hana", 0, "hana: resumed")])
        self.assertEqual(run.call_args.args[0][1:], [str(broadcast.AGENTS), "resume", f"--why={broadcast.UNPAUSE_WHY}",
                                                     "--", str(runner.id)])

    def test_unpause_announcement_restarts_stopped_directors_before_the_send(self) -> None:
        for restarts, expected_exit, line in (
            ([broadcast.DirectorRestart("trunk", 0, "")], 0, "Restarted trunk."),
            ([broadcast.DirectorRestart("trunk", 2, "trunk: no pane")], 1, "trunk: restart failed: trunk: no pane"),
        ):
            with self.subTest(line=line):
                for path in self.root.glob("send-*.json"):
                    path.unlink()

                def restart(planned: list[broadcast.DirectorRestart] = restarts) -> list[broadcast.DirectorRestart]:
                    self.assertEqual(self.sends(), [])
                    return planned

                with patch.object(broadcast, "restart_stopped_directors", side_effect=restart) as called:
                    result, output, errors = self.run_main("--announcement", "--unpause", "--units", "Back to work.")
                called.assert_called_once_with()
                self.assertEqual((result, errors), (expected_exit, ""), output)
                self.assertEqual(output.splitlines()[0], line)
                self.assertEqual(len(self.sends()), 1)

    def test_unpause_needs_an_announcement_to_all_productions(self) -> None:
        for flags in (["--unpause", "--units"], ["--announcement", "--unpause", "--production", "hana", "--units"],
                      ["--announcement", "--unpause", "--of", "trunk", "--workers"]):
            with self.subTest(flags=flags), patch.object(broadcast, "restart_stopped_directors") as called:
                result, _, errors = self.run_main(*flags, "Back to work.")
                self.assertEqual(result, 2)
                self.assertIn("usage:", errors)
                called.assert_not_called()


if __name__ == "__main__":
    _ = unittest.main()

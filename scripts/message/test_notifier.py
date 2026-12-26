"""Notifier CLI behavior with an isolated clock, session and send command."""

from __future__ import annotations

from scripts.lib.process_supervisor import launch as launch_process

import json
import os
import runpy
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import cast, override
from unittest import mock
from zoneinfo import ZoneInfo
from uuid import uuid4

from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.fork_command_test_support import serve_commands, shell_request
from scripts.lib.fork_test_support import ForkChildren, forked_main
from scripts.production import staff
from scripts.production.production_doc import read_production
from scripts.production.update_registration import scheduled_prompt
from scripts.production.staff_test_support import isolated_staff_file, fixture_runtime_id, recorded_showrunner
from scripts.message.process_test_support import OwnedTestProcesses
from scripts.direct.wait_for_test_state import wait_until
from scripts.lib.socket_test_support import shared_socket_directory
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS
from scripts.lib.checkout_test_support import copy_runtime
from scripts.lib import user_zone
from scripts.lib.shell_test_support import fixture_zsh_environment
from scripts.production.cli_fixture import invoke_cli, process_boundary, process_boundary_for_case
from scripts.lint.memory_test_support import write_config_fixture


SCRIPT = Path(__file__).with_name("notifier.sh")
NOW = 1_700_000_123
MINUTE = NOW - NOW % 60


def serve_timer_helpers(server: socket.socket) -> int:
    """Load the code before the test creates the owner. Only a child reads the timer data."""
    from scripts.message import review_hold, roster, send
    from scripts.production import update_registration

    def run(argv: list[str], folder: Path, environment: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
        def main() -> int:
            send.STATE = review_hold.message_state_directory()
            send.SESSIONS = Path.home() / ".claude" / "sessions"
            if argv[0] == send.__file__:
                return send.release_entry(argv[1:])
            if argv[0] == update_registration.__file__:
                return update_registration.main()
            # The sender script reads the owner and creates the roster for this delivery.
            assert Path(argv[0]).name == "scheduled-send.py"
            _ = runpy.run_path(argv[0], run_name="__main__")
            return 0

        return forked_main(main, argv, environment, folder, timeout=timeout)

    _ = roster  # The sender script imports this module in each child.
    serve_commands(server, run)
    return 0


class NotifierTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.owned: OwnedTestProcesses = OwnedTestProcesses()
        self.launch_pids: Path = Path()
        self.blocked_pids: Path = Path()
        self.root: Path = Path()
        self.state_dir: Path = Path()
        self.sessions_dir: Path = Path()
        self.send_args: Path = Path()
        self.fake_send: Path = Path()
        self.launcher_dir: Path = Path()
        self.timer_fds: tuple[int, ...] = ()
        self.socket_path: Path = Path()
        self.live_socket: socket.socket = socket.socket(socket.AF_UNIX)

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _ = write_config_fixture(self.root / "config/user_zone.conf")
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            **fixture_zsh_environment(),
            "NOTIFIER_PLATFORM": "linux",
        })))
        _ = self.enterContext(isolated_staff_file(self.root / "staff.json", {}))
        self.owned = OwnedTestProcesses()
        self.addCleanup(self.owned.finish)
        self.launch_pids = self.root / "launch-pids"
        self.owned.group_markers.append(self.launch_pids)
        self.blocked_pids = self.root / "blocked-pids"
        self.owned.markers.append(self.blocked_pids)
        self.state_dir = self.root / "state"
        self.sessions_dir = self.root / "sessions"
        self.sessions_dir.mkdir()
        self.send_args = self.root / "send.args"
        self.fake_send = self.root / "fake-send"
        _ = self.fake_send.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$FAKE_SEND_ARGS"\nprintf "fake send result\\n"\nexit "$FAKE_SEND_RC"\n')
        self.fake_send.chmod(0o755)
        launcher_dir = self.root / "launcher-bin"
        launcher_dir.mkdir()
        launcher = launcher_dir / "systemd-run"
        # The caller installs the inherited ownership marker before launch.
        # set -m starts the monitor shell in its own process group on Linux and macOS; $! is its pid and group.
        _ = launcher.write_text(
            "\n".join((
                "#!/bin/sh",
                "set -m",
                'while [ "$1" != -- ]; do shift; done',
                "shift",
                """/bin/sh -c '"$@"; code=$?; printf %s "$code" > "$0/run-exit-$$"' """
                + f'{shlex.quote(str(self.root))} "$@" </dev/null >/dev/null 2>&1 &',
                f'printf "%s\\n" "$!" >> {shlex.quote(str(self.launch_pids))}',
            )) + "\n"
        )
        launcher.chmod(0o755)
        self.launcher_dir = launcher_dir
        self.addCleanup(self.live_socket.close)
        self.socket_path = Path(self.enterContext(shared_socket_directory())) / "live.sock"
        self.live_socket.bind(str(self.socket_path))
        self.record("sid-1")

    def scheduled_owner(self, name: str = "demo") -> tuple[staff.StaffRow, Path]:
        _ = subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
        doc = self.root / "production.md"
        _ = doc.write_text(f"# Production — {name}\n\n## Production Context\n\n"
                           + "- **Merge branch:** main\n"
                           + "- **Updates:** every 2 minutes\n")
        owner = recorded_showrunner(name, doc)
        self.record(owner.current_session)
        return owner, doc

    def test_tick_registers_the_refusal_scan_without_a_showrunner(self) -> None:
        hostname = self.launcher_dir / "hostname"
        _ = hostname.write_text("#!/bin/sh\necho natedev\n")
        hostname.chmod(0o755)
        with mock.patch.dict(os.environ, {"NOTIFIER_REFUSED_ACTIONS": "1"}):
            _ = self.successful("tick")
            folder = self.state_dir / "refused-actions"
            configuration = (folder / "conf").read_text()
            self.assertIn("EVERY=1\n", configuration)
            self.assertIn("-m scripts.production.refused_actions scan\n", configuration)
            _ = self.successful("stop", "refused-actions")
            _ = self.successful("tick", now=MINUTE + 60)
            self.assertIn("ENABLED=0\n", (folder / "state").read_text())
            self.assertEqual((folder / "conf").read_text(), configuration)
        self.assertFalse(self.launch_pids.exists())

    def test_tick_installs_and_runs_refusals_only_on_natedev(self) -> None:
        hostname = self.launcher_dir / "hostname"
        _ = hostname.write_text("#!/bin/sh\necho mac\n")
        hostname.chmod(0o755)
        with mock.patch.dict(os.environ, {"NOTIFIER_REFUSED_ACTIONS": "1"}):
            _ = self.successful("tick")
            self.assertFalse((self.state_dir / "refused-actions").exists())
            _ = self.successful("new", "refused-actions", "--every", "1", "--run", "true")
            _ = self.successful("tick", now=MINUTE + 60)
        self.assertFalse(self.launch_pids.exists())

    def test_fixed_timer_delivers_to_current_session_after_clear_without_rewriting_its_target(self) -> None:
        owner, doc = self.scheduled_owner()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.root / "home")})))
        current = staff.native_id(fixture_runtime_id("timer-after-clear"))
        _ = self.successful("new", "example", "--to", "session:" + owner.id,
                            "--every", "2", "--prompt", "scheduled")
        configuration = self.state_dir / "example" / "conf"
        before = configuration.read_bytes(), configuration.stat().st_mtime_ns
        for index, change in enumerate(("session", "name", "document"), start=1):
            with self.subTest(change=change):
                if change == "session":
                    owner = staff.update_current_session(owner.current_session, current)
                    self.record(current)
                elif change == "name":
                    owner = staff.rename(owner.id, "renamed-demo")
                else:
                    moved = doc.with_name("moved-production.md")
                    _ = doc.rename(moved)
                    _ = moved.write_text(moved.read_text().replace("every 2 minutes", "every 7 minutes"))
                    assert isinstance(owner.doc, staff.LiveDoc)
                    owner = staff.set_doc(owner.id, staff.LiveDoc(owner.doc.machine, moved))
                _ = self.successful("tick", now=MINUTE + 120 * index)
                arguments = self.send_args.read_text().splitlines()
                self.assertEqual(arguments[arguments.index("--to") + 1], "uds:" + str(self.socket_path))
                self.assertEqual(arguments[arguments.index("--from") + 1], "showrunner-timer-" + owner.name)
                prompt = arguments[arguments.index("--text") + 1:]
                delivered = "\n".join(prompt)
                self.assertIn("--production " + owner.name, delivered)
                self.assertIn("every 7 minutes" if change == "document" else "every 2 minutes", delivered)
                self.assertEqual(self.conf()["TARGET"], "session:" + owner.id)
                self.assertEqual(self.conf()["PROMPT"], "scheduled")
                self.assertNotIn("PROMPT_FILE", self.conf())
                self.assertNotIn("FROM", self.conf())
                self.assertEqual((configuration.read_bytes(), configuration.stat().st_mtime_ns), before)
        retained = staff.by_id(owner.id)
        assert retained is not None
        self.assertEqual(retained.current_session, current)

    def start_timer_helpers(self) -> int:
        children = self.enterContext(ForkChildren())
        server, client = socket.socketpair()
        _ = self.enterContext(server)
        _ = self.enterContext(client)
        # Multiprocessing replaces the standard input of its child.
        stdin = os.dup(0)
        self.addCleanup(os.close, stdin)

        def serve() -> int:
            _ = os.dup2(stdin, 0)
            sys.stdin = open(0, encoding="utf-8", closefd=False)
            return serve_timer_helpers(server)

        _ = children.start(serve, close_fds=(client.fileno(), self.live_socket.fileno()))
        server.close()
        return client.fileno()

    def use_timer_helpers(self, notifier: Path, sender: Path, command: Path, fd: int) -> None:
        # Each tick has one due timer. Its three shell commands run in sequence.
        scripts = notifier.parents[1]
        source = SCRIPT.parents[1]
        python = scripts / "lib/py"
        _ = python.write_text(f"""#!/bin/bash
set -eu
if [[ "$1" == {shlex.quote(str(scripts))}/* ]]; then
    script=${{1#{shlex.quote(str(scripts))}/}}
    shift
    set -- {shlex.quote(str(source))}/"$script" "$@"
fi
case "${{1##*/}} ${{2-}}" in
    "send.py scheduled-target"|"update_registration.py delivery"|"scheduled-send.py --to") ;;
    *) exec {shlex.quote(str(source / "lib/py"))} "$@" ;;
esac
{shell_request(fd)}""")
        _ = command.write_text("#!/bin/sh\nexec " + shlex.join([str(python), str(sender)]) + ' "$@"\n')
        self.timer_fds = (fd,)
        _ = self.enterContext(mock.patch(__name__ + ".SCRIPT", notifier))

    def test_scheduled_timer_without_a_socket_reuses_its_delivery_id_after_a_move(self) -> None:
        fd = self.start_timer_helpers()
        prefix = f"i1716-{uuid4().hex[:8]}-1"
        row, _document = self.scheduled_owner(f"{prefix}-showrunner")
        name = "fixture-renamed-showrunner"
        row = staff.rename(row.id, name)
        config_dir = Path(os.environ["CONF_DIR"])
        for config in ("machines", "send"):
            _ = write_config_fixture(config_dir / f"{config}.conf")
        _ = write_config_fixture(config_dir / "staff.conf", "# range: 1..\ndelivery_receipt_days=7\n")
        _ = write_config_fixture(config_dir / "send_repeat_guard.conf", "# whole: 3..\nrepeat_count=10\n")
        sender = self.root / "scheduled-send.py"
        _ = sender.write_text("""import json, os, sys
from pathlib import Path
from unittest.mock import patch
from scripts.message import codex_daemon, roster, send
from scripts.production import staff

args = sys.argv[1:]
if "--to" not in args:
    raise SystemExit(0)
Path(os.environ["FAKE_SEND_ARGS"]).write_text("\\n".join(args))
host = os.environ["NOTICE_MACHINE"]
identity = args[args.index("--to") + 1].removeprefix("staff:")
owner = staff.resolve_owner(staff.snapshot(), staff.StaffId(identity))
assert isinstance(owner, staff.StaffOwner)
root = Path(os.environ["XDG_STATE_HOME"])
thread = owner.native_session
entry = roster.RosterEntry(
    machine=host, kind="codex", role="showrunner", name=owner.row.name, status="idle",
    reach=roster.Messageable(f"codex:{thread}"), cwd=str(root), showrunner=roster.RunsProduction(owner.row.name),
    director=roster.NoDirector(), assignment=roster.NotAWorker(), thread=roster.CodexThread(thread),
    daemon=codex_daemon.CodexDaemon(root, root / "codex.sock"),
)

def queue(daemon, thread, text, **options):
    assert daemon.socket == root / "codex.sock"
    options["before_request"]()
    with (root / "deliveries.jsonl").open("a") as output:
        output.write(json.dumps([thread, text]) + "\\n")
    if os.environ.get("NOTICE_QUEUE_UNCONFIRMED"):
        return codex_daemon.QueueUnconfirmed("fixture lost the queue reply")
    return codex_daemon.Queued()

with (patch.object(send, "machine", return_value=host),
      patch.object(roster, "roster", return_value=roster.Roster([entry], [])),
      patch.object(codex_daemon, "client_attached", return_value=codex_daemon.ClientPresence.ATTACHED),
      patch.object(codex_daemon, "queue", side_effect=queue)):
    result = send.send(send.parse(args))
print(result.outcome.upper() + ": " + result.detail)
raise SystemExit(int(os.environ["FAKE_SEND_RC"]) or send.EXIT[result.outcome])
""")
        py = SCRIPT.parents[1] / "lib/py"
        _ = self.fake_send.write_text("#!/bin/sh\nexec "
                                     + shlex.join([str(py), str(sender)]) + ' "$@"\n')
        state = self.root / "private-state"
        state.mkdir()
        _ = cast(object, self.enterContext(mock.patch.dict(
            os.environ, {"XDG_STATE_HOME": str(state), "NOTICE_MACHINE": "natedev"})))
        _ = self.successful("new", name, "--to", f"session:{row.id}", "--every", "2", "--prompt", "scheduled",
                            "--test-role", row.kind)
        (self.sessions_dir / "live.json").unlink()
        started = datetime.fromtimestamp(NOW, ZoneInfo("UTC"))
        row = staff.publish_owner(row, row.current_session, "codex", "natedev", started_at=started)
        command = self.fake_send
        notifier, calls = self.record_fire_processes()
        with (mock.patch(__name__ + ".SCRIPT", notifier), mock.patch.dict(os.environ, {"SHOWN_ZONE": "UTC"})):
            _ = self.successful("fire", name, now=MINUTE + 120, send_rc=3)
        self.assertEqual(calls.read_text().splitlines(), [
            "send.py scheduled-target", "update_registration.py delivery", "send.py --to",
        ])
        self.assertTrue(self.send_args.exists(), (self.state_dir / name / "fire.log").read_text())
        first = self.send_args.read_text().splitlines()
        self.assertEqual(first[first.index("--to") + 1], f"staff:{row.id}")
        self.assertIn(f"--production {name}", "\n".join(first))
        receipt = first[first.index("--delivery-id") + 1]
        self.assertTrue(staff.delivery_recorded(row.id, receipt))
        self.use_timer_helpers(notifier, sender, command, fd)
        record = staff.snapshot()
        current = record.by_id(row.id)
        assert current is not None and isinstance(current.ownership, staff.RecordedOwnership)
        fenced = replace(current, ownership=replace(current.ownership, fenced=True))
        write_text_atomic(self.root / "staff.json", replace(
            record, rows=tuple(fenced if member.id == row.id else member for member in record.rows)).encode())
        successor = staff.publish_owner(fenced, staff.native_id(fixture_runtime_id(f"{prefix}-successor")),
                                        "codex", "mac", started_at=started)
        with mock.patch.dict(os.environ, {"NOTICE_MACHINE": "mac"}):
            _ = self.successful("tick", now=MINUTE + 240)
            retry = self.send_args.read_text().splitlines()
            self.assertEqual(retry, first)
            _ = self.successful("tick", now=MINUTE + 360)
        following = self.send_args.read_text().splitlines()
        self.assertEqual(following[following.index("--to") + 1], f"staff:{row.id}")
        self.assertNotEqual(following[following.index("--delivery-id") + 1], receipt)
        deliveries = [cast(tuple[str, str], json.loads(line))
                      for line in (state / "deliveries.jsonl").read_text().splitlines()]
        self.assertEqual([thread for thread, _text in deliveries], [row.current_session, successor.current_session])

        with mock.patch.dict(os.environ, {"NOTICE_MACHINE": "mac"}):
            with mock.patch.dict(os.environ, {"NOTICE_QUEUE_UNCONFIRMED": "1"}):
                _ = self.successful("tick", now=MINUTE + 480)
            uncertain = self.send_args.read_text().splitlines()
            uncertain_id = uncertain[uncertain.index("--delivery-id") + 1]
            _ = self.successful("tick", now=MINUTE + 600)
        following = self.send_args.read_text().splitlines()
        following_id = following[following.index("--delivery-id") + 1]
        self.assertNotEqual(following_id, uncertain_id)
        self.assertFalse(staff.delivery_recorded(row.id, uncertain_id))
        fire_log = (self.state_dir / name / "fire.log").read_text()
        self.assertTrue(staff.delivery_recorded(row.id, following_id), fire_log)
        self.assertEqual(fire_log.count("KEPT: fixture lost the queue reply"), 1, fire_log)
        queued, = (state / "message/queue").glob("*.jsonl")
        entry = cast(dict[str, object], json.loads(queued.read_text()))
        self.assertEqual((entry["to"], entry["key"]), (f"staff:{row.id}", uncertain_id))
        delivered = [cast(tuple[str, str], json.loads(line))
                     for line in (state / "deliveries.jsonl").read_text().splitlines()]
        self.assertEqual([thread for thread, _text in delivered],
                         [row.current_session, successor.current_session, successor.current_session,
                          successor.current_session])

    def test_tick_drains_repeat_notices_only_from_the_configured_local_state(self) -> None:
        pending = self.root / "repeat-outbox"
        pending.mkdir()
        launched = self.root / "drain.argv"
        launcher = self.launcher_dir / "systemd-run"
        _ = launcher.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {shlex.quote(str(launched))}\n')
        config = self.root / "selected"
        _ = write_config_fixture(config / "user_zone.conf")
        with mock.patch.dict(os.environ, {"NOTIFIER_REPEAT_STATE": str(pending),
                                         "CONF_DIR": str(config), "XDG_STATE_HOME": str(self.root / "xdg")}):
            _ = self.successful("tick")
            _ = self.successful("tick")
        arguments = launched.read_text().splitlines()
        self.assertIn("--no-block", arguments)
        self.assertIn("SEND_REPEAT_STATE=" + str(pending), arguments)
        self.assertIn("CONF_DIR=" + str(config), arguments)
        self.assertIn("XDG_STATE_HOME=" + str(self.root / "xdg"), arguments)
        self.assertEqual(arguments[-2:], [str(self.fake_send), "repeat-notices"])
        self.assertIn("notices", arguments)
        self.assertTrue(any(value.endswith("/repeat_guard.py") for value in arguments))
        self.assertFalse(self.send_args.exists(), "the tick ran the drain synchronously")

    def test_only_the_default_tick_checks_result_mailboxes(self) -> None:
        calls = self.root / "launches"
        launcher = self.launcher_dir / "systemd-run"
        _ = launcher.write_text(f'#!/bin/sh\nprintf "%s " "$@" >> {shlex.quote(str(calls))}\n')
        _ = self.successful("tick")
        self.assertFalse(calls.exists())
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        queue = home / ".local/state/message/queue"
        queue.mkdir(parents=True, exist_ok=True)
        for row, dangling in (
            ({"reason": "busy"}, ""),
            ({"reason": "Detached run result."}, ""),
            ({"key": "kept-handoff:kept-attempt:one"}, ""),
            ({"key": "kept-handoff:kept:two", "text": "Detached run: two"}, ""),
            ({"result_context": {"role": "source", "after_stop": False}}, ""),
            ({"reason": "Detached run result."}, "a.jsonl"),
            ({"reason": "Detached run result."}, "z.jsonl"),
        ):
            if dangling:
                (queue / dangling).symlink_to(queue / "missing")
            _ = (queue / "worker.jsonl").write_text(json.dumps(row) + "\n")
            calls.unlink(missing_ok=True)
            result = subprocess.run(["zsh", str(SCRIPT), "tick"], env=self.owned.environment({
                **os.environ, "HOME": str(home), "XDG_STATE_HOME": str(home / ".local/state"),
                "NOTIFIER_STATE_DIR": "", "PATH": f"{self.launcher_dir}{os.pathsep}{os.environ['PATH']}",
            }), capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            if dangling:
                (queue / dangling).unlink()
            with self.subTest(row=row, dangling=dangling):
                if row.get("reason") == "busy":
                    self.assertNotIn("send.py", calls.read_text())
                    continue
                self.assertIn("send.py check-reply-timers", calls.read_text())
                self.assertIn("send.py check-reply-timers --results-only", calls.read_text())

    def test_a_tick_checks_only_for_a_late_alert_of_cargo_courier(self) -> None:
        calls = self.root / "launches"
        _ = (self.launcher_dir / "systemd-run").write_text(f'#!/bin/sh\nprintf "%s " "$@" >> {shlex.quote(str(calls))}\n')
        state = self.root / "home/.local/state"
        pending = state / "cargo-courier/mailboxes/staff-one/pending"
        pending.mkdir(parents=True)
        told = state / "message/courier-unread.told"
        told.parent.mkdir(parents=True)
        mail = pending / "one.json"

        def starts_the_check() -> bool:
            calls.unlink(missing_ok=True)
            result = subprocess.run(["zsh", str(SCRIPT), "tick"], env=self.owned.environment({
                **os.environ, "HOME": str(self.root / "home"), "XDG_STATE_HOME": str(state),
                "NOTIFIER_STATE_DIR": "", "PATH": f"{self.launcher_dir}{os.pathsep}{os.environ['PATH']}",
            }), capture_output=True, text=True, timeout=TEST_HANG_GUARD_SECS, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            return "courier_unread.py" in calls.read_text()

        self.assertFalse(starts_the_check())
        alert = '{"reason":"service_notice","priority":"urgent"}'
        for text, minutes, expected in ((alert, 13, False), (alert, 16, True),
                                        ('{"reason":"no_session","priority":"urgent"}', 16, False),
                                        ('{"reason":"service_notice","priority":"routine"}', 16, False)):
            with self.subTest(text=text, minutes=minutes):
                _ = mail.write_text(text)
                at = time.time() - minutes * 60
                os.utime(mail, (at, at))
                self.assertIs(starts_the_check(), expected)
        _ = mail.write_text(alert)
        os.utime(mail, (0, 0))
        _ = told.write_text("one")
        self.assertFalse(starts_the_check())
        second = pending / "two.json"
        _ = second.write_text('{"priority": "urgent", "reason": "service_notice"}')
        os.utime(second, (0, 0))
        self.assertTrue(starts_the_check())
        _ = told.write_text("one\ntwo")
        self.assertFalse(starts_the_check())
        second.unlink()
        self.assertTrue(starts_the_check())
        # The check must also see the end of a condition that nate knows.
        mail.unlink()
        _ = told.write_text("one")
        self.assertTrue(starts_the_check())

    def test_legacy_tick_adds_no_job_process_and_a_pending_job_enables_the_retry(self) -> None:
        launched = self.root / "job-retry.argv"
        result = self.root / "job-retry.log"
        launcher = self.launcher_dir / "systemd-run"
        _ = launcher.write_text(f'''#!/bin/sh
printf "%s\\n" "$@" >> {shlex.quote(str(launched))}
while [ "$1" != -- ]; do shift; done
shift
env -u STAFF_FILE "$@" > {shlex.quote(str(result))} 2>&1
''')
        _ = self.new()
        _ = self.successful("tick", now=MINUTE + 120)
        self.assertTrue(self.send_args.is_file())
        self.assertFalse(launched.exists())

        staff_file = Path(os.environ["STAFF_FILE"])
        pending = staff_file.parent / "document-jobs/pending"
        pending.mkdir(parents=True)
        job = pending.parent / f"i1716-{uuid4().hex[:8]}-job"
        job.mkdir()
        pointer = pending / "saved-job"
        _ = pointer.write_text(str(job) + "\n")
        _ = self.successful("tick", now=MINUTE + 240)
        arguments = launched.read_text().splitlines()
        self.assertEqual(arguments.count("--no-block"), 1)
        self.assertIn(f"STAFF_FILE={staff_file}", arguments)
        self.assertEqual(arguments[-1], "retry-document-notices")
        self.assertTrue(arguments[-2].endswith("/herdr/turn_end.py"))
        self.assertFalse(pointer.exists())
        self.assertEqual(result.read_text(), "")

        _ = launched.unlink()
        home = self.root / "default-home"
        default_pending = home / ".local/state/staff/document-jobs/pending"
        default_pending.mkdir(parents=True)
        default_pointer = default_pending / "saved-job"
        _ = default_pointer.write_text(str(job) + "\n")
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            _ = os.environ.pop("STAFF_FILE")
            _ = self.successful("tick", now=MINUTE + 360)
        arguments = launched.read_text().splitlines()
        command = arguments[arguments.index("--") + 1:]
        self.assertEqual(len(command), 3)
        self.assertTrue(command[0].endswith("/lib/py"))
        self.assertEqual(command[-1], "retry-document-notices")
        self.assertFalse(default_pointer.exists())
        self.assertEqual(result.read_text(), "")

    def record(self, session_id: str, path: Path | None = None, updated: int = 1) -> None:
        record = {
            "pid": os.getpid(), "name": "showrunner", "sessionId": session_id,
            "messagingSocketPath": str(self.socket_path if path is None else path),
            "updatedAt": updated,
        }
        _ = (self.sessions_dir / "live.json").write_text(json.dumps(record))

    def run_cli(self, *args: str, now: int = NOW, send_rc: int = 0) -> subprocess.CompletedProcess[str]:
        command = ["zsh", str(SCRIPT), *args]
        environment = self.owned.environment({
            **os.environ,
            "CONF_DIR": os.environ.get("CONF_DIR", str(self.root / "config")),
            "NOTIFIER_STATE_DIR": str(self.state_dir),
            "NOTIFIER_SESSIONS_DIR": str(self.sessions_dir),
            "NOTIFIER_SEND": str(self.fake_send),
            "NOTIFIER_NOW_EPOCH": str(now),
            "FAKE_SEND_ARGS": str(self.send_args),
            "FAKE_SEND_RC": str(send_rc),
            "PATH": f"{self.launcher_dir}{os.pathsep}{os.environ['PATH']}",
        })
        if not process_boundary_for_case(self) and "SHOWN_ZONE" not in environment:
            try:
                zone = invoke_cli(user_zone, user_zone.main, [], environment, self.root)
            except Exception:
                # The shell ignores helper failures and uses the machine zone.
                environment["SHOWN_ZONE"] = ""
            else:
                environment["SHOWN_ZONE"] = zone.stdout.rstrip("\n") if zone.returncode == 0 else ""
        if args[:1] not in (("tick",), ("fire",)):
            return subprocess.run(command, env=environment, capture_output=True, text=True,
                                  timeout=TEST_HANG_GUARD_SECS, check=False)
        # A tick or fire command can leave jobs that need a guardian until test cleanup.
        child = self.enterContext(launch_process(
            command, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, pass_fds=self.timer_fds,
        ))
        output, errors = child.communicate(timeout=TEST_HANG_GUARD_SECS)
        return subprocess.CompletedProcess(command, child.wait(), output, errors)

    def successful(self, *args: str, now: int = NOW, send_rc: int = 0) -> str:
        result = self.run_cli(*args, now=now, send_rc=send_rc)
        self.assertEqual(result.returncode, 0, (args, result.stdout, result.stderr))
        return result.stdout

    def new(self, *extra: str, every: int = 2) -> str:
        return self.successful(
            "new", "example", "--to", "session:sid-1", "--every", str(every),
            "--command", "the scheduled prompt", *extra,
        )

    def state(self) -> dict[str, str]:
        return dict(line.split("=", 1) for line in (self.state_dir / "example" / "state").read_text().splitlines())

    def conf(self) -> dict[str, str]:
        return dict(line.split("=", 1) for line in (self.state_dir / "example" / "conf").read_text().splitlines())

    def lines(self) -> list[str]:
        path = self.state_dir / "example" / "fire.log"
        return path.read_text().splitlines() if path.exists() else []

    def wait_for_text(self, path: Path, expected: str, *, observe_launch: bool = False) -> str:
        def ready() -> bool:
            if path.exists() and expected in path.read_text():
                return True
            if observe_launch:
                self.assertTrue(self.launch_pids.exists(), "the fake launcher did not start a child")
                pid = self.launch_pids.read_text().splitlines()[-1]
                status = self.root / ("run-exit-" + pid)
                self.assertFalse(status.exists(), f"child {pid} exited before {path}: "
                                 + (status.read_text() if status.exists() else ""))
            return False

        wait_until(ready, path.parent)
        return path.read_text()

    def fail_mv_to(self, filename: str) -> Path:
        real_mv = shutil.which("mv")
        self.assertIsNotNone(real_mv)
        assert real_mv is not None
        stub = self.launcher_dir / "mv"
        _ = stub.write_text(
            "\n".join((
                "#!/bin/sh",
                "destination=",
                'for argument in "$@"; do destination=$argument; done',
                f'case "$destination" in */{filename}) exit 23 ;; esac',
                f'exec "{real_mv}" "$@"',
            )) + "\n"
        )
        stub.chmod(0o755)
        return stub

    def test_minute_rule_new_preserves_existing_state_and_retargets(self) -> None:
        self.assertTrue(self.new().startswith(f"next_due={MINUTE + 120} ("))
        self.assertEqual(self.state()["ENABLED"], "1")
        self.assertEqual(self.state()["NEXT_DUE"], str(MINUTE + 120))
        before = self.state()
        _ = self.successful(
            "new", "example", "--to", "other", "--every", "5", "--command", "new text",
            now=NOW + 90,
        )
        self.assertEqual(self.state(), before)
        self.assertEqual((self.conf()["TARGET"], self.conf()["EVERY"]), ("other", "5"))

    def test_new_state_write_failure_leaves_no_conf(self) -> None:
        _ = self.fail_mv_to("state")
        result = self.run_cli(
            "new", "example", "--to", "session:sid-1", "--every", "2",
            "--command", "the scheduled prompt",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.state_dir / "example" / "conf").exists())

    def test_new_conf_write_failure_is_completed_by_next_new(self) -> None:
        stub = self.fail_mv_to("conf")
        result = self.run_cli(
            "new", "example", "--to", "session:sid-1", "--every", "2",
            "--command", "the scheduled prompt",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.state_dir / "example" / "state").exists())
        self.assertFalse((self.state_dir / "example" / "conf").exists())
        self.assertNotIn("example", self.successful("status"))

        stub.unlink()
        _ = self.new()
        self.assertTrue((self.state_dir / "example" / "conf").exists())
        _ = self.successful("tick", now=MINUTE + 120)
        self.assertEqual(len(self.lines()), 1)

    def test_start_stop_restart_and_interval_schedules(self) -> None:
        _ = self.new()
        _ = self.successful("stop", "example")
        self.assertEqual(self.state()["ENABLED"], "0")
        _ = self.successful("tick", now=MINUTE + 120)
        self.assertEqual(self.lines(), [])
        self.assertTrue(self.successful("start", "example", now=NOW + 75).startswith(f"next_due={MINUTE + 180} ("))
        self.assertEqual(self.state()["ENABLED"], "1")
        self.assertTrue(self.successful("restart", "example", now=NOW + 130).startswith(f"next_due={MINUTE + 240} ("))
        self.assertEqual(self.state()["LAST_RESTART"], str(NOW + 130))
        self.assertTrue(self.successful("interval", "example", "3", now=NOW + 190).startswith(f"next_due={MINUTE + 360} ("))
        self.assertEqual(self.conf()["EVERY"], "3")
        self.assertEqual(self.run_cli("interval", "example", "0").returncode, 2)

    def test_resume_keeps_an_upcoming_due_time_and_enabled_state(self) -> None:
        _ = self.new()
        due = self.state()["NEXT_DUE"]
        _ = self.successful("stop", "example")
        output = self.successful("resume", "example", now=MINUTE + 60)
        self.assertTrue(output.startswith(f"next_due={due} ("), output)
        self.assertEqual(self.state()["ENABLED"], "1")
        self.assertEqual(self.state()["NEXT_DUE"], due)

        before = self.state()
        output = self.successful("resume", "example", now=MINUTE + 90)
        self.assertTrue(output.startswith(f"next_due={due} ("), output)
        self.assertEqual(self.state(), before)

    def test_resume_keeps_a_past_due_time_then_tick_sends_once(self) -> None:
        _ = self.new()
        due = self.state()["NEXT_DUE"]
        _ = self.successful("stop", "example")
        output = self.successful("resume", "example", now=MINUTE + 180)
        self.assertTrue(output.startswith(f"next_due={due} ("), output)
        self.assertEqual(self.state()["ENABLED"], "1")
        self.assertEqual(self.state()["NEXT_DUE"], due)

        _ = self.successful("tick", now=MINUTE + 180)
        self.assertEqual(len(self.lines()), 1)
        self.assertEqual(self.state()["LAST_SENT"], str(MINUTE + 180))
        _ = self.successful("tick", now=MINUTE + 180)
        self.assertEqual(len(self.lines()), 1)

    @process_boundary
    def test_aligned_schedule_lands_on_the_clock(self) -> None:
        def at(zone: str, hour: int, minute: int) -> int:
            return int(datetime(2026, 10, 5, hour, minute, 30, tzinfo=ZoneInfo(zone)).timestamp())

        def next_due(*args: str, now: int) -> int:
            return int(self.successful(*args, now=now).split("=", 1)[1].split(" ", 1)[0])

        la = "America/Los_Angeles"
        with mock.patch.dict(os.environ, {"TZ": la}):
            _ = self.new(every=60)
            self.assertEqual(next_due("align", "example", "on", now=at(la, 10, 5)), at(la, 11, 0) - 30)
            self.assertEqual(self.conf()["ALIGN"], "1")
            self.assertIn("every 60 min on the clock, enabled", self.successful("status", "example"))
            _ = self.successful("tick", now=at(la, 11, 0))
            self.assertEqual(int(self.state()["NEXT_DUE"]), at(la, 12, 0) - 30)
            # A slot under half an interval away is skipped.
            self.assertEqual(next_due("restart", "example", now=at(la, 11, 55)), at(la, 13, 0) - 30)
            self.assertEqual(next_due("interval", "example", "30", now=at(la, 12, 10)), at(la, 12, 30) - 30)
            self.assertEqual(next_due("align", "example", "off", now=at(la, 12, 10)), at(la, 12, 40) - 30)
            self.assertEqual(self.run_cli("align", "example", "maybe").returncode, 2)
        kolkata = "Asia/Kolkata"
        with mock.patch.dict(os.environ, {"TZ": kolkata}):
            _ = self.successful("interval", "example", "60")
            self.assertEqual(next_due("align", "example", "on", now=at(kolkata, 10, 5)), at(kolkata, 11, 0) - 30)

    def test_unpause_restarts_only_a_timer_the_pause_stopped_and_nobody_stopped_since(self) -> None:
        _ = self.new()
        _ = self.successful("pause", "example")
        self.assertEqual((self.state()["ENABLED"], self.state()["PAUSED"]), ("0", "1"))
        self.assertIn("next_due=", self.successful("unpause", "example"))
        self.assertEqual(self.state()["ENABLED"], "1")
        self.assertNotIn("PAUSED", self.state())
        # Stopped during the pause: the stop clears the mark, so unpause leaves it stopped.
        _ = self.successful("pause", "example")
        _ = self.successful("stop", "example")
        self.assertEqual(self.successful("unpause", "example"), "")
        self.assertEqual(self.state()["ENABLED"], "0")
        # Stopped before the pause: the pause has nothing to stop and leaves no mark.
        _ = self.successful("pause", "example")
        self.assertNotIn("PAUSED", self.state())
        self.assertEqual(self.successful("unpause", "example"), "")
        self.assertEqual(self.state()["ENABLED"], "0")
        # Started again during the pause: the start clears the mark, and the timer keeps running.
        _ = self.successful("start", "example")
        _ = self.successful("pause", "example")
        _ = self.successful("resume", "example")
        self.assertNotIn("PAUSED", self.state())
        _ = self.successful("stop", "example")
        self.assertEqual(self.successful("unpause", "example"), "")
        # A tick keeps the mark of a paused timer.
        _ = self.successful("start", "example")
        _ = self.successful("pause", "example")
        _ = self.successful("tick", now=NOW + 600)
        self.assertEqual(self.state()["PAUSED"], "1")

    @process_boundary
    def test_due_tick_send_arguments_and_log_format(self) -> None:
        _ = self.new("--from", "sender", "--timeout", "7")
        _ = self.successful("tick", now=MINUTE + 120)
        self.assertEqual((self.state_dir / ".last_tick").read_text().strip(), str(MINUTE + 120))
        self.assertEqual(self.send_args.read_text().splitlines(), [
            "--to", f"uds:{self.socket_path}", "--from", "sender", "--key", "notifier-example",
            "--summary", "scheduled update", "--timeout", "7", "--text", "the scheduled prompt",
        ])
        self.assertEqual(self.state()["LAST_SENT"], str(MINUTE + 120))
        self.assertEqual(self.state()["NEXT_DUE"], str(MINUTE + 240))
        self.assertRegex(self.lines()[-1], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d .+ / \d\d:\d\d:\d\d UTC \| exit 0 \| to session:sid-1 uds:.+ \| fake send result$")

    def record_fire_processes(self) -> tuple[Path, Path]:
        scripts = self.root / "fixture-checkout/scripts"
        (scripts / "message").mkdir(parents=True)
        (scripts / "lib").mkdir()
        notifier = scripts / "message/notifier.sh"
        _ = notifier.write_text(SCRIPT.read_text())
        calls = self.root / "fire-processes"
        python = scripts / "lib/py"
        source = SCRIPT.parents[1]
        _ = python.write_text(
            "#!/bin/sh\n"
            + 'printf "%s %s\\n" "${1##*/}" "${2-}" >> ' + shlex.quote(str(calls)) + "\n"
            + f'script=${{1#{shlex.quote(str(scripts))}/}}\nshift\n'
            + f'exec {shlex.quote(str(source / "lib/py"))} {shlex.quote(str(source))}/"$script" "$@"\n'
        )
        python.chmod(0o755)
        sender = self.root / "recorded-send"
        _ = sender.write_text(
            "#!/bin/sh\n"
            + f'printf "send.py %s\\n" "$1" >> {shlex.quote(str(calls))}\n'
            + f'exec {shlex.quote(str(self.fake_send))} "$@"\n'
        )
        sender.chmod(0o755)
        _ = self.enterContext(mock.patch.object(self, "fake_send", sender))
        return notifier, calls

    def test_legacy_scheduled_prompt_fire_ignores_schedule_and_hold_without_owner_lookup(self) -> None:
        owner = self.scheduled_owner()[0]
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(self.root / "home"), "SHOWN_ZONE": "UTC",
        })))
        _ = self.successful("new", "example", "--to", "session:" + owner.id, "--every", "2",
                            "--prompt", "scheduled", "--hold")
        configuration = self.state_dir / "example" / "conf"
        with configuration.open("a") as output:
            _ = output.write("FROM=showrunner-timer-old-name\n")
        before = configuration.read_bytes()
        notifier, calls = self.record_fire_processes()
        fire_processes = ["sessions.py member-socket", "update_registration.py delivery", "send.py --to"]
        with mock.patch(__name__ + ".SCRIPT", notifier):
            _ = self.successful("fire", "example")
        self.assertEqual(calls.read_text().splitlines(), fire_processes)
        arguments = self.send_args.read_text().splitlines()
        self.assertIn("--text", arguments)
        self.assertEqual(arguments[arguments.index("--from") + 1], "showrunner-timer-" + owner.name)
        self.assertIn("--production " + owner.name, "\n".join(arguments[arguments.index("--text") + 1:]))
        self.assertEqual("\n".join(arguments[arguments.index("--text") + 1:]),
                         scheduled_prompt(2, read_production(owner.id)))
        self.assertEqual(self.state()["NEXT_DUE"], str(MINUTE + 120))
        with mock.patch(__name__ + ".SCRIPT", notifier):
            _ = self.successful("fire", "example", now=NOW + 1)
        self.assertEqual(calls.read_text().splitlines(), fire_processes * 2)
        self.assertEqual(len([line for line in self.lines() if " | exit 0 | " in line]), 2)
        self.assertEqual(configuration.read_bytes(), before)

    def test_failed_scheduled_prompt_skips_delivery_with_one_error_line(self) -> None:
        owner, doc = self.scheduled_owner()
        _ = cast(object, self.enterContext(mock.patch.dict(os.environ, {"HOME": str(self.root / "home")})))
        _ = self.successful("new", "example", "--to", "session:" + owner.id, "--every", "2",
                            "--prompt", "scheduled")
        document = doc.read_bytes()
        doc.unlink()
        result = self.run_cli("tick", now=MINUTE + 120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn("prompt", result.stderr)
        self.assertFalse(self.send_args.exists())
        _ = doc.write_bytes(document)
        scripts = self.root / "scripts"
        (scripts / "message").mkdir(parents=True)
        (scripts / "production").mkdir()
        (scripts / "lib").mkdir()
        notifier = scripts / "message/notifier.sh"
        _ = notifier.write_text(SCRIPT.read_text())
        source = SCRIPT.parents[1]
        _ = shutil.copyfile(source / "production/update_registration.py", scripts / "production/update_registration.py")
        (scripts / "message/sessions.py").symlink_to(source / "message/sessions.py")
        template = self.root / "commands/showrunner/produce.md"
        template.parent.mkdir(parents=True)
        _ = template.write_text("The prompt:\n\n> \n>\n\n**A tick**\n")
        copy_runtime(self.root)
        python = scripts / "lib/py"
        wrapper = ("#!/bin/sh\n"
                   + f'exec {shlex.quote(str(source / "lib/py"))} "$@"\n')
        _ = python.write_text(wrapper)
        python.chmod(0o755)
        for defect in ("empty template", "missing separator", "empty framed prompt", "old command"):
            with self.subTest(defect=defect):
                self.send_args.unlink(missing_ok=True)
                if defect != "empty template":
                    output = "showrunner-timer-demo" + ("\n\n" if defect == "empty framed prompt" else "")
                    response = ("printf '%s\\n' 'invalid choice: delivery' >&2; exit 2" if defect == "old command"
                                else f"printf '%s' {shlex.quote(output)}; exit 0")
                    _ = python.write_text(
                        "#!/bin/sh\n"
                        + 'case "$1" in */production/update_registration.py) '
                        + response + " ;; esac\n"
                        + wrapper.removeprefix("#!/bin/sh\n")
                    )
                with mock.patch(__name__ + ".SCRIPT", notifier):
                    result = self.run_cli("fire", "example")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                self.assertIn("prompt", result.stderr)
                self.assertFalse(self.send_args.exists())
                if defect == "old command":
                    self.assertIn("invalid choice: delivery", result.stderr)

    def test_check_exit_one_skips_and_exit_two_removes(self) -> None:
        _ = self.new("--check", "/bin/sh -c 'exit 1'")
        _ = self.successful("tick", now=MINUTE + 120)
        self.assertIn(" | skip check exit 1", self.lines()[-1])
        self.assertFalse(self.send_args.exists())
        _ = self.new("--check", "/bin/sh -c 'exit 2'")
        _ = self.successful("fire", "example")
        self.assertFalse((self.state_dir / "example").exists())
        self.assertIn("removed example (check exit 2)", (self.state_dir / "notifier.log").read_text())

    def test_check_timeout_skips_send_and_releases_tick(self) -> None:
        check = self.root / "slow-check"
        blocked = self.root / "check-blocked"
        os.mkfifo(blocked)
        _ = check.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$$\" >> {self.blocked_pids}\nexec /bin/cat < {blocked}\n")
        check.chmod(0o755)
        _ = self.new("--check", str(check), "--timeout", "1")
        result = self.run_cli("tick", now=MINUTE + 120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(" | skip check timeout", self.lines()[-1], result.stderr)
        self.assertFalse(self.send_args.exists())

    def test_empty_prompt_sources_do_not_create_an_instance(self) -> None:
        for source in ("--command", "--prompt"):
            with self.subTest(source=source):
                result = self.run_cli(
                    "new", "example", "--to", "session:sid-1", "--every", "2", source, "",
                )
                self.assertEqual(result.returncode, 2)
                self.assertFalse((self.state_dir / "example").exists())

    def test_tick_runs_clear_check_only_while_emergencies_are_recorded(self) -> None:
        emergencies = self.root / "emergencies.json"
        with mock.patch.dict(os.environ, {"NOTIFIER_EMERGENCIES": str(emergencies)}):
            _ = self.successful("tick")
            self.assertFalse(self.send_args.exists())
            _ = emergencies.write_text('[{"key": "github-cold"}]\n')
            _ = self.successful("tick")
            self.assertEqual(self.send_args.read_text(), "clear-check\n")
            self.assertFalse((self.state_dir / "notifier.log").exists())
            _ = self.successful("tick", send_rc=3)
        self.assertIn("clear-check: fake send result", (self.state_dir / "notifier.log").read_text())

    def test_tick_retries_question_push_retirement_only_when_bindings_exist(self) -> None:
        notify = self.root / "notify"
        with mock.patch.dict(os.environ, {"NOTIFY_STATE_DIR": str(notify)}):
            _ = self.successful("tick")
            self.assertFalse(self.send_args.exists())
            bindings = notify / "question-pushes"
            bindings.mkdir(parents=True)
            _ = (bindings / "fixture.json").write_text("{}")
            _ = self.successful("tick")
            self.assertEqual(self.send_args.read_text().splitlines(), ["question-push-drain"])
            self.send_args.unlink()
            _ = (notify / "silence-kept.jsonl").write_text("{}\n")
            _ = self.successful("tick")
        self.assertEqual(self.send_args.read_text().splitlines(), ["question-push-release"])

    def test_tick_on_another_notifier_state_never_reads_the_real_emergencies(self) -> None:
        state = self.root / "xdg"
        (state / "message").mkdir(parents=True)
        _ = (state / "message" / "emergencies.json").write_text('[{"key": "github-cold"}]\n')
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(state)}):
            _ = self.successful("tick")
        self.assertFalse(self.send_args.exists())

    def test_tick_with_existing_state_does_not_call_mkdir(self) -> None:
        _ = self.new()
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        mkdir_marker = self.root / "mkdir.called"
        fake_mkdir = fake_bin / "mkdir"
        _ = fake_mkdir.write_text(f"#!/bin/sh\nprintf called > '{mkdir_marker}'\nexit 1\n")
        fake_mkdir.chmod(0o755)
        result = subprocess.run(
            ["zsh", str(SCRIPT), "tick"],
            env=self.owned.environment({
                **os.environ,
                "PATH": os.pathsep.join((str(fake_bin), str(self.launcher_dir), os.environ["PATH"])),
                "NOTIFIER_STATE_DIR": str(self.state_dir),
                "NOTIFIER_SESSIONS_DIR": str(self.sessions_dir),
                "NOTIFIER_SEND": str(self.fake_send),
                "NOTIFIER_NOW_EPOCH": str(NOW),
                "FAKE_SEND_ARGS": str(self.send_args),
                "FAKE_SEND_RC": "0",
            }),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(mkdir_marker.exists())

    def test_unreadable_session_records_are_logged_as_a_failed_lookup(self) -> None:
        _ = self.new()
        self.live_socket.close()
        self.socket_path.unlink()
        _ = (self.sessions_dir / "broken.json").write_text("{ not json")
        _ = self.successful("fire", "example")
        self.assertIn(" | skip session lookup exit 3", self.lines()[-1])
        self.assertFalse(self.send_args.exists())

    def test_check_zero_and_missing_session(self) -> None:
        _ = self.new("--check", "/bin/sh -c 'exit 0'")
        _ = self.successful("fire", "example")
        self.assertTrue(self.send_args.exists())
        self.send_args.unlink()
        self.live_socket.close()
        self.socket_path.unlink()
        _ = self.successful("fire", "example")
        self.assertIn(" | skip session not running", self.lines()[-1])
        self.assertFalse(self.send_args.exists())

    def test_hold_skips_then_releases_on_socket_change(self) -> None:
        _ = self.new("--hold")
        _ = self.successful("tick", now=MINUTE + 120)
        _ = self.successful("tick", now=MINUTE + 240)
        self.assertIn(" | skip hold", self.lines()[-1])
        other = socket.socket(socket.AF_UNIX)
        self.addCleanup(other.close)
        new_path = Path(self.enterContext(shared_socket_directory())) / "replacement.sock"
        other.bind(str(new_path))
        self.record("sid-1", new_path, updated=2)
        _ = self.successful("tick", now=MINUTE + 360)
        self.assertTrue(any("hold released: socket changed" in line for line in self.lines()))
        self.assertEqual(self.state()["LAST_TARGET"], str(new_path))

    def test_hold_releases_after_two_intervals(self) -> None:
        _ = self.new("--hold")
        _ = self.successful("tick", now=MINUTE + 120)
        _ = self.successful("tick", now=MINUTE + 240)
        _ = self.successful("tick", now=MINUTE + 360)
        self.assertTrue(any("hold released: two intervals" in line for line in self.lines()))
        self.assertEqual(len([line for line in self.lines() if " | exit 0 | " in line]), 2)

    def test_health_absent_stale_stopped_and_two_failed_sends(self) -> None:
        self.assertEqual(self.run_cli("health", "missing").stdout.strip(), "failing: no instance")
        _ = self.new()
        self.assertIn("failing: no tick since", self.run_cli("health", "example").stdout)
        _ = self.successful("tick")
        self.assertEqual(self.successful("health", "example").strip(), "ok")
        _ = self.successful("fire", "example", send_rc=3)
        _ = self.successful("fire", "example", send_rc=1)
        failing = self.run_cli("health", "example")
        self.assertEqual(failing.returncode, 1)
        self.assertEqual(failing.stdout.strip(), "failing: last two sends exit 3, 1")
        _ = self.successful("fire", "example", send_rc=0)
        _ = self.successful("fire", "example", send_rc=3)
        self.assertEqual(self.successful("health", "example").strip(), "ok")
        _ = self.successful("stop", "example")
        self.assertEqual(self.successful("health", "example").strip(), "ok: stopped")
        self.assertIn("failing: no tick since", self.run_cli("health", "example", now=NOW + 121).stdout)

    def test_status_remove_and_usage(self) -> None:
        _ = self.new()
        self.assertIn("example → session:sid-1 every 2 min, enabled", self.successful("status", "example"))
        self.assertIn("example every 2 min next ", self.successful("status"))
        self.assertIn("last_tick=", self.successful("status"))
        for args in (("new", "bad/name", "--to", "x", "--every", "1", "--command", "x"),
                     ("new", "x", "--to", "x", "--every", "0", "--command", "x")):
            self.assertEqual(self.run_cli(*args).returncode, 2)
        self.assertIn("[--test-role <kind>]", self.run_cli().stderr)
        _ = self.successful("remove", "example")
        _ = self.successful("remove", "example")
        self.assertEqual(self.run_cli("status", "example").returncode, 1)

    def test_health_reports_the_first_failed_tick_without_sending(self) -> None:
        _ = self.successful("new", "example", "--every", "1", "--run", "/bin/sh -c 'exit 7'")
        _ = self.successful("tick")
        fire_log = self.state_dir / "example" / "fire.log"
        _ = fire_log.write_text("earlier | run exit 3\nlater | run timeout\n")
        self.assertEqual(self.successful("health", "example").strip(), "ok")
        for code, minute in ((7, 1), (9, 2)):
            with self.subTest(code=code):
                now = MINUTE + minute * 60
                _ = self.successful("new", "example", "--every", "1", "--run", f"/bin/sh -c 'exit {code}'", now=now)
                _ = self.successful("tick", now=now)
                _ = self.wait_for_text(fire_log, f"run result exit {code}")
                self.assertFalse(self.send_args.exists())
                failing = self.run_cli("health", "example", now=now)
                self.assertEqual(failing.returncode, 1)
                self.assertEqual(failing.stdout.strip(), f"failing: last run exit {code}")
                self.assertFalse(self.send_args.exists())

    def test_health_recovers_after_a_successful_run(self) -> None:
        _ = self.successful("tick")
        for code in (3, 0, 7):
            with self.subTest(code=code):
                _ = self.successful("new", "example", "--every", "1", "--run", f"/bin/sh -c 'exit {code}'")
                _ = self.successful("fire", "example")
                health = self.run_cli("health", "example")
                self.assertEqual(health.returncode, 1 if code else 0)
                self.assertEqual(health.stdout.strip(), f"failing: last run exit {code}" if code else "ok")
        self.assertEqual([line.rsplit(" | ", 1)[-1] for line in self.lines()],
                         ["run result exit 3", "run result exit 0", "run result exit 7"])

    def test_run_only_tick_logs_success_without_sending(self) -> None:
        output = self.root / "runs"
        command = f"/bin/sh -c 'printf run >> {output}'"
        _ = self.successful("new", "example", "--every", "1", "--run", command)
        self.assertIn(f"example runs {command} every 1 min", self.successful("status", "example"))
        _ = self.successful("tick", now=MINUTE + 60)
        self.assertEqual(self.wait_for_text(output, "run"), "run")
        self.assertFalse(self.send_args.exists())
        fire_log = self.state_dir / "example" / "fire.log"
        _ = self.wait_for_text(fire_log, "run result exit 0")
        self.assertEqual([line.rsplit(" | ", 1)[-1] for line in self.lines()], ["run result exit 0"])
        _ = self.successful("tick", now=MINUTE + 60)
        self.assertEqual(output.read_text(), "run")
        _ = self.successful("tick", now=MINUTE + 120)
        self.assertEqual(self.wait_for_text(output, "runrun"), "runrun")

    def test_a_marked_line_of_a_run_stays_in_the_fire_log(self) -> None:
        job = self.root / "job"
        _ = job.write_text("#!/bin/sh\necho 'plain line'\necho 'fire-log: unit-one: not refused: a | b' >&2\n")
        job.chmod(0o755)
        _ = self.successful("new", "example", "--every", "1", "--run", str(job))
        _ = self.successful("tick", now=MINUTE + 60)
        _ = self.wait_for_text(self.state_dir / "example" / "fire.log", "run result exit 0")
        self.assertEqual([line.split(" | ", 1)[-1] for line in self.lines()],
                         ["unit-one: not refused: a | b", "run result exit 0"])
        self.assertEqual(self.run_cli("health", "example", now=MINUTE + 60).returncode, 0)

    def test_overlapping_runs_keep_their_own_marked_lines(self) -> None:
        job = self.root / "job"
        # The first run starts the second run and waits for its end.
        _ = job.write_text(f"#!/bin/sh\nif mkdir {shlex.quote(str(self.root / 'first'))} 2>/dev/null; then\n"
                           + f"echo 'fire-log: first'\nzsh {shlex.quote(str(SCRIPT))} fire example >/dev/null\n"
                           + "else echo 'fire-log: second'; fi\n")
        job.chmod(0o755)
        _ = self.successful("new", "example", "--every", "1", "--run", str(job))
        folder = self.state_dir / "example"
        _ = (folder / ".run-log.999999999.1").write_text("from a stopped run\n")
        _ = self.successful("fire", "example")
        self.assertEqual([line.split(" | ", 1)[-1] for line in self.lines()],
                         ["second", "run result exit 0", "first", "run result exit 0"])
        self.assertEqual((folder / "run.log").read_text(), "fire-log: first\n")
        self.assertEqual(list(folder.glob(".run-*")), [])

    def test_health_fails_after_one_run_timeout(self) -> None:
        slow = self.root / "slow-run"
        blocked = self.root / "run-blocked"
        os.mkfifo(blocked)
        _ = slow.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$$\" >> {self.blocked_pids}\nexec /bin/cat < {blocked}\n")
        slow.chmod(0o755)
        _ = self.successful("new", "example", "--every", "1", "--run", str(slow), "--timeout", "1")
        _ = self.successful("tick", now=MINUTE + 60)
        _ = self.wait_for_text(self.state_dir / "example" / "fire.log", "run result timeout")
        failing = self.run_cli("health", "example", now=MINUTE + 60)
        self.assertEqual(failing.returncode, 1)
        self.assertEqual(failing.stdout.strip(), "failing: last run timeout")
        self.assertEqual(list((self.state_dir / "example").glob(".run-*")), [])
        self.assertFalse(self.send_args.exists())

    def test_run_marker_wait_reports_an_exited_child(self) -> None:
        job = self.root / "job"
        _ = job.write_text("#!/bin/sh\nexit 9\n")
        job.chmod(0o755)
        _ = self.successful("new", "example", "--every", "1", "--run", str(job))
        _ = self.successful("tick", now=MINUTE + 60)
        with self.assertRaisesRegex(AssertionError, "exited before"):
            _ = self.wait_for_text(self.root / "missing-marker", "started", observe_launch=True)

    def test_run_marker_wait_reports_a_missing_child(self) -> None:
        with self.assertRaisesRegex(AssertionError, "did not start a child"):
            _ = self.wait_for_text(self.root / "missing-marker", "started", observe_launch=True)

    def test_run_only_job_survives_tick_process_group_exit_and_logs_failure(self) -> None:
        started = self.root / "started"
        finished = self.root / "finished"
        job = self.root / "job"
        _ = job.write_text(
            f"#!/bin/sh\nprintf started > {started}\nsleep 0.5\n"
            + f"printf finished > {finished}\nexit 7\n"
        )
        job.chmod(0o755)
        _ = self.successful("new", "example", "--every", "1", "--run", str(job))
        tick = self.enterContext(launch_process(
            ["zsh", str(SCRIPT), "tick"],
            env=self.owned.environment({
                **os.environ,
                "PATH": f"{self.launcher_dir}{os.pathsep}{os.environ['PATH']}",
                "NOTIFIER_STATE_DIR": str(self.state_dir),
                "NOTIFIER_SESSIONS_DIR": str(self.sessions_dir),
                "NOTIFIER_NOW_EPOCH": str(MINUTE + 60),
            }),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ))
        try:
            _, stderr = tick.communicate(timeout=TEST_HANG_GUARD_SECS)
            self.assertEqual(tick.returncode, 0, stderr)
            _ = self.wait_for_text(started, "started", observe_launch=True)
            self.assertFalse(finished.exists())
        finally:
            if tick.poll() is None:
                tick.kill()
            _ = tick.wait(timeout=TEST_HANG_GUARD_SECS)
        self.assertEqual(self.wait_for_text(finished, "finished"), "finished")
        _ = self.wait_for_text(self.state_dir / "example" / "fire.log", "run result exit 7")

    def fake_launchctl(self) -> Path:
        """Install a fake launchctl that, like macOS 27, starts a submitted job only on kickstart."""
        launcher = self.launcher_dir / "launchctl"
        _ = launcher.write_text(
            """#!/usr/bin/env -S zsh -f
zmodload -F zsh/files b:zf_mv
zmodload zsh/zselect
state=$FAKE_LAUNCHCTL_STATE
case $1 in
  submit)
    label=${@[${@[(i)-l]}+1]}
    print -rn -- $label > $state/submitted
    print -r -- ${(qq)@[${@[(i)--]}+1,-1]} > $state/$label.command ;;
  kickstart)
    print -rn -- $2 > $state/kickstarted
    (( FAKE_LAUNCHCTL_KICKSTART_RC )) && exit $FAKE_LAUNCHCTL_KICKSTART_RC
    label=${2#*/*/}
    command=(${(Q)${(z)"$(<$state/$label.command)"}})
    # zsh cannot start a job group without a terminal; /bin/sh set -m can on Linux and macOS.
    /bin/sh -c 'set -m; "$@" </dev/null >/dev/null 2>&1 & echo $!' sh $0 loop $label $command > $state/pid.tmp
    zf_mv $state/pid.tmp $state/pid ;;
  loop)
    label=$2
    shift 2
    while [[ ! -e $state/$label.removed ]]; do
      "$@"
      zselect -t 5
    done ;;
  remove)
    result=before-fire
    [[ -e $FAKE_LAUNCHCTL_FIRE && "$(<$FAKE_LAUNCHCTL_FIRE)" == *"run result exit 7"* ]] && result=after-fire
    print -rn -- $result > $state/$2.removed ;;
esac
"""
        )
        launcher.chmod(0o755)
        launch_state = self.root / "launchctl-state"
        launch_state.mkdir()

        self.owned.group_markers.append(launch_state / "pid")
        return launch_state

    def tick_mac_run_only(self, launch_state: Path, runs: Path, kickstart_rc: int = 0) -> Path:
        fire_log = self.state_dir / "example" / "fire.log"
        with mock.patch.dict(os.environ, {
            "NOTIFIER_PLATFORM": "darwin",
            "FAKE_LAUNCHCTL_STATE": str(launch_state),
            "FAKE_LAUNCHCTL_FIRE": str(fire_log),
            "FAKE_LAUNCHCTL_KICKSTART_RC": str(kickstart_rc),
        }):
            _ = self.successful(
                "new", "example", "--every", "1", "--run",
                f"/bin/sh -c 'printf run >> {runs}; exit 7'",
            )
            _ = self.successful("tick", now=MINUTE + 60)
        return fire_log

    def test_mac_run_only_job_removes_label_after_fire_log_and_runs_once(self) -> None:
        launch_state = self.fake_launchctl()
        runs = self.root / "mac-runs"
        fire_log = self.tick_mac_run_only(launch_state, runs)
        self.assertEqual(self.wait_for_text(fire_log, "run result exit 7").count("run result exit 7"), 1)
        self.assertEqual(self.wait_for_text(runs, "run"), "run")
        label = (launch_state / "submitted").read_text()
        self.assertEqual((launch_state / "kickstarted").read_text(), f"gui/{os.getuid()}/{label}")
        removed = launch_state / f"{label}.removed"
        self.assertEqual(self.wait_for_text(removed, "after-fire"), "after-fire")
        self.assertEqual(runs.read_text(), "run")

    def test_mac_run_only_failed_kickstart_removes_label_and_runs_after_tick(self) -> None:
        launch_state = self.fake_launchctl()
        runs = self.root / "mac-runs"
        fire_log = self.tick_mac_run_only(launch_state, runs, kickstart_rc=1)
        label = (launch_state / "submitted").read_text()
        self.assertEqual((launch_state / f"{label}.removed").read_text(), "before-fire")
        self.assertIn(
            "run launcher unavailable: example; waiting after tick",
            (self.state_dir / "notifier.log").read_text(),
        )
        self.assertEqual(fire_log.read_text().count("run result exit 7"), 1)
        self.assertEqual(runs.read_text(), "run")
        self.assertFalse((launch_state / "pid").exists())

    def test_run_only_long_run_does_not_hold_tick_or_other_due_instance(self) -> None:
        started_file = self.root / "started"
        finished_file = self.root / "finished"
        slow = self.root / "slow-run"
        release_file = self.root / "release-run"
        _ = slow.write_text(
            f"#!/bin/sh\nprintf started > {started_file}\n"
            + f"while [ ! -e {release_file} ]; do sleep 0.01; done\n"
            + f"printf finished > {finished_file}\nexit 7\n"
        )
        slow.chmod(0o755)
        _ = self.successful("new", "example", "--every", "1", "--run", str(slow), "--timeout", "30")
        _ = self.successful("new", "other", "--to", "session:sid-1", "--every", "1", "--command", "due")
        _ = self.successful("tick", now=MINUTE + 60)
        _ = self.wait_for_text(started_file, "started")
        self.assertFalse(finished_file.exists())
        self.assertTrue(self.send_args.exists())
        _ = release_file.write_text("release")
        _ = self.wait_for_text(finished_file, "finished")
        _ = self.wait_for_text(self.state_dir / "example" / "fire.log", "run result exit 7")

    def test_run_only_run_log_captures_stderr_and_replaces_previous_run(self) -> None:
        run_log = self.state_dir / "example" / "run.log"
        _ = self.successful("new", "example", "--every", "1", "--run", "/bin/sh -c 'echo first >&2'")
        _ = self.successful("tick", now=MINUTE + 60)
        self.assertEqual(self.wait_for_text(run_log, "first"), "first\n")
        _ = self.successful("new", "example", "--every", "1", "--run", "/bin/sh -c 'echo second >&2'")
        _ = self.successful("tick", now=MINUTE + 120)
        self.assertEqual(self.wait_for_text(run_log, "second"), "second\n")

    def test_run_only_rejects_delivery_and_check_options(self) -> None:
        for option, value in (("--to", "session:sid-1"), ("--command", "prompt"),
                              ("--prompt-file", "/tmp/prompt"), ("--check", "/bin/true")):
            with self.subTest(option=option):
                result = self.run_cli("new", "example", "--every", "1", "--run", "/bin/true", option, value)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertFalse((self.state_dir / "example").exists())


if __name__ == "__main__":
    _ = unittest.main()

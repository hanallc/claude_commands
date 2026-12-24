"""Exercise the console watch with a local server and a private sender."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from threading import Event, Thread
from typing import cast, override
from unittest.mock import patch

from scripts.lib.shell_test_support import fixture_zsh_environment
from scripts.lint.memory_test_support import write_config_fixture
from scripts.message import send, session_send
from scripts.production import duty_alert, staff
from scripts.review_links import console_watch


class ConsoleWatchTests(unittest.TestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.root: Path = Path()
        self.started: Event = Event()
        self.release: Event = Event()
        self.release.set()
        self.silent: bool = False
        self.answer_delay: float = 0
        self.status: int = 200
        self.body: bytes = b""

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        test = self

        class Console(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path != "/console/health":
                    self.send_error(404)
                    return
                test.started.set()
                if test.silent:
                    _ = test.release.wait(5)
                    return
                if not test.release.wait(5):
                    return
                if test.answer_delay:
                    _ = Event().wait(test.answer_delay)
                self.send_response(test.status)
                self.end_headers()
                _ = self.wfile.write(test.body)

            @override
            def log_message(self, format: str, *args: object) -> None:
                del format, args

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Console))
        thread = Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.release.set)
        _ = write_config_fixture(self.root / "console.conf", "for_you.host=fixture-console\n")
        _ = write_config_fixture(self.root / "review_links.conf", f"server_port={server.server_port}\n"
                                 + "console_down.no_answer_seconds=1\n"
                                 + "console_down.alert_after_seconds=20\nconsole_down.alert_recipient=build-queue-alerts\n")
        _ = cast(object, self.enterContext(patch.dict(os.environ, {
            **fixture_zsh_environment(), "HOME": str(self.root), "XDG_STATE_HOME": str(self.root),
            "XDG_RUNTIME_DIR": str(self.root / "runtime"),
            "CONF_DIR": str(self.root), "USER_ZONE": "Asia/Bangkok", "REVIEW_LINKS_HOST": "127.0.0.1",
            "PATH": f"{self.root}{os.pathsep}{os.environ['PATH']}",
        })))

    def executable(self, name: str, body: str) -> None:
        script = self.root / name
        _ = script.write_text("#!/bin/sh\n" + body)
        script.chmod(0o755)

    def test_outages_and_retry(self) -> None:
        self.executable("systemctl", "echo inactive\nexit 3\n")
        sender = self.root / "send.py"
        _ = sender.write_text("""import json, os, sys
from pathlib import Path
root = Path(os.environ["HOME"])
with (root / "attempts").open("a") as stream:
    print(json.dumps(sys.argv[1:]), file=stream)
result = (root / "result").read_text()
print(result + ": delivery")
sys.exit({"FAILED": 3, "QUEUED": 1}.get(result, 0))
""")
        _ = self.enterContext(patch.object(session_send, "SEND_SCRIPT", sender))
        holder = duty_alert.Recipient(staff.StaffId("fixture-team"))
        recipient = self.enterContext(patch.object(duty_alert, "recipient", return_value=holder))
        start = datetime(2026, 12, 22, 1, 2, 3, tzinfo=UTC)
        attempts = self.root / "attempts"

        def read(second: int, status: int, result: str = "SENT") -> None:
            self.status = status
            _ = (self.root / "result").write_text(result)
            console_watch.check(start + timedelta(seconds=second))

        read(0, 502)
        read(15, 200)
        read(30, 404)
        read(60, 404)
        read(75, 503)
        read(94, 503)
        self.assertFalse(attempts.exists())
        read(95, 503, "FAILED")
        self.assertEqual(len(attempts.read_text().splitlines()), 1)
        read(110, 503, "QUEUED")
        read(125, 503, "SKIPPED")
        read(140, 503)
        read(150, 200)
        self.body = b'{"code":"console_down"}'
        read(160, 503)
        read(180, 503)
        read(210, 503)
        failed, retry, queued, second = [cast(list[str], json.loads(line)) for line in attempts.read_text().splitlines()]
        self.assertEqual([failed, failed], [retry, queued])
        _ = write_config_fixture(self.root / "send.conf", "delivery_timeout=40\n")
        options = send.parse(retry)
        self.assertTrue(options.urgent)
        self.assertEqual(options.repeat_minutes, 52560000)
        self.assertNotEqual(retry[retry.index("--key") + 1], second[second.index("--key") + 1])
        self.assertEqual(retry[retry.index("--to") + 1], "staff:fixture-team")
        self.assertIn("--urgent", retry)
        self.assertEqual(recipient.call_args.args[0], staff.Duty.BUILD_QUEUE_ALERTS)
        message = retry[retry.index("--text") + 1]
        self.assertIn("2026-12-22 08:03:18 +07", message)
        self.assertIn("does not answer", message)
        self.assertIn("inactive", message)
        self.assertIn("disk refuses writes", second[second.index("--text") + 1])

        read(220, 200)
        blocked = self.root / "blocked"
        blocked.touch()
        errors = StringIO()
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(blocked)}), redirect_stderr(errors):
            read(230, 503)
            read(245, 503)
        self.assertIn("Cannot save the console outage state", errors.getvalue())
        lines = attempts.read_text().splitlines()
        self.assertEqual(len(lines), 6)
        first, repeat = [cast(list[str], json.loads(line)) for line in lines[-2:]]
        self.assertEqual(first[first.index("--key") + 1], repeat[repeat.index("--key") + 1])
        self.assertIn("disk refuses writes", lines[-1])

        # One test second represents 60 seconds. A 20-second answer clears the pending outage.
        self.body = b""
        read(260, 502)
        self.answer_delay = 20 / 60
        read(290, 200)
        self.assertEqual(attempts.read_text().splitlines(), lines)
        self.assertFalse((self.root / "runtime/alerts/console-down").exists())

        self.answer_delay = 0
        self.silent = True
        self.release.clear()
        try:
            read(300, 200)
            self.assertEqual(len(attempts.read_text().splitlines()), len(lines) + 1)
            read(360, 200)
        finally:
            self.release.set()
        alerts = attempts.read_text().splitlines()
        self.assertEqual(len(alerts), len(lines) + 1)
        self.assertIn("2026-12-22 08:07:03 +07", alerts[-1])
        self.assertIn("does not answer", alerts[-1])

    def test_a_slow_connection_is_not_a_refused_connection(self) -> None:
        with patch.object(HTTPConnection, "request", side_effect=TimeoutError):
            self.assertIs(console_watch.health(1), console_watch.Health.READ_TIMEOUT)
        with patch.object(HTTPConnection, "request", side_effect=ConnectionRefusedError):
            self.assertIs(console_watch.health(1), console_watch.Health.NO_ANSWER)
        errors = StringIO()
        with (patch.object(console_watch, "console_address", side_effect=subprocess.TimeoutExpired("tailscale", 2)),
              redirect_stderr(errors)):
            console_watch.check(datetime(2026, 12, 22, 1, 2, 3, tzinfo=UTC))
        self.assertIn("nothing asked the console", errors.getvalue())
        self.assertFalse((self.root / "runtime/alerts/console-down").exists())

    def test_tick_returns_before_the_health_read_ends(self) -> None:
        self.executable("hostname", "echo fixture-console\n")
        self.executable("systemd-run", """
case " $* " in
  *" --unit console-watch "*) ;;
  *) exit 0 ;;
esac
case " $* " in
  *" --no-block "*) ;;
  *) exit 1 ;;
esac
while [ "$1" != -- ]; do shift; done
shift
"$@" </dev/null >/dev/null 2>&1 &
""")
        notifier = Path(__file__).resolve().parents[1] / "message/notifier.sh"
        environment = dict(os.environ, NOTIFIER_PLATFORM="linux", NOTIFIER_STATE_DIR="", STAFF_FILE=str(self.root / "staff"))
        self.release.clear()
        with subprocess.Popen(["zsh", str(notifier), "tick"], env=environment) as tick:
            try:
                self.assertTrue(self.started.wait(10))
                self.assertEqual(tick.wait(timeout=1), 0)
            finally:
                self.release.set()

"""A slow build queue is not a run with no permission (List 6487)."""
from __future__ import annotations

from collections.abc import Sequence
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import threading
import time
from typing import override
import unittest
from unittest import mock

from scripts.build_queue import admission_wire as wire, machine_pin_client
from scripts.direct.verify_machine_pin_test_support import ENV_NEEDS_MAC_PIN, PARSER_FUNCTIONS
from scripts.lib.shell_test_support import shell_functions
from scripts.lib.socket_test_support import short_socket_directory
from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

PIN = wire.MachinePin("mac", "bob", "Mac proof")
REPOSITORY = Path(__file__).resolve().parents[2]
# Longer than query_timeout_seconds (0.5), the limit that made a slow answer read as no permission.
SLOW_SECONDS = 0.8
CLOSE, SILENT = "close", "silent"
type Turn = tuple[float, wire.Reply] | str


class MachinePinClientTests(unittest.TestCase):
    root: Path = Path()
    held: list[socket.socket] = []

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(short_socket_directory()))
        self.held = []
        config = self.root / "config"
        config.mkdir()
        _ = shutil.copy(REPOSITORY / "config/build_admission.conf", config)
        self.limit(20)
        _ = self.enterContext(mock.patch.dict(os.environ, {  # pyright: ignore[reportAny]
            "CONF_DIR": str(config), "ADMISSION_SOCKET": str(self.root / "queue"), "BUILDLOG_RUN": ""}))

    def limit(self, seconds: int) -> None:
        _ = (self.root / "config/waits.conf").write_text(f"# whole: 1..\nsize.fast.seconds={seconds}\n")

    def queue(self, *turns: Turn) -> None:
        """Serve one connection for each turn: close it, keep it silent, or answer after a delay."""
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(self.root / "queue"))
        listener.listen()

        def serve() -> None:
            for turn in turns:
                try:
                    connection = listener.accept()[0]
                except OSError:
                    return
                if turn == SILENT:
                    self.held.append(connection)
                    continue
                with connection:
                    line = connection.recv(65536)
                    if isinstance(turn, str):
                        continue
                    self.assertIsInstance(wire.parse_request(line.decode()), wire.MachinePinRequest)
                    _ = threading.Event().wait(turn[0])
                    connection.sendall(wire.encode_reply(turn[1]).encode())

        thread = threading.Thread(target=serve, name="fake-queue", daemon=True)
        thread.start()

        def stop() -> None:
            listener.shutdown(socket.SHUT_RDWR)
            listener.close()
            thread.join(TEST_HANG_GUARD_SECS)
            for connection in self.held:
                connection.close()

        self.addCleanup(stop)

    def verify(self, *words: str) -> subprocess.CompletedProcess[str]:
        """Read the words with the real parser of verify.sh and the real client."""
        direct = REPOSITORY / "scripts/direct"
        script = "\n".join((
            "set -u", shell_functions(direct / "verify.sh", "read_machine_pin", "report_missing_machine_pin_answer", *PARSER_FUNCTIONS),
            f"VERIFY_START_DIR={shlex.quote(str(direct))} MACHINE_PIN= MACHINE_PIN_NO_ANSWER= MACHINE_PIN_READ=0 CMD=test",
            "VERIFY_CALL_ENVIRONMENT=(SHOTS=1)", shlex.join(("parse_routing_arguments", "sample", *words)),
            "report_missing_machine_pin_answer",
            'printf "%s\\n" "$MAC_ONLY" "$NO_CACHE" "${VERIFY_MAC_ENVIRONMENT[*]:-}"'))
        return subprocess.run(["bash", "-c", script], cwd=self.root, text=True, capture_output=True,
                              timeout=TEST_HANG_GUARD_SECS)

    def test_a_slow_answer_gives_the_permission(self) -> None:
        self.queue((SLOW_SECONDS, PIN))
        self.assertEqual(machine_pin_client.machine_pin(), PIN)

    def test_a_connection_that_closes_with_no_answer_is_asked_again(self) -> None:
        self.queue(CLOSE, (0, PIN))
        self.assertEqual(machine_pin_client.machine_pin(), PIN)

    def test_an_answer_with_no_permission_stays_no_permission(self) -> None:
        self.queue((0, wire.MachinePin("")))
        self.assertEqual(machine_pin_client.machine_pin(), wire.MachinePin(""))

    def test_the_wait_for_a_silent_queue_ends(self) -> None:
        self.limit(1)
        self.queue(SILENT)
        self.assertEqual(machine_pin_client.machine_pin(),
                         machine_pin_client.NoAnswer("no answer from the build queue in 1 s"))

    def test_a_missing_queue_and_a_refusal_wait_for_nothing(self) -> None:
        with mock.patch.object(time, "sleep", side_effect=AssertionError("waited")):
            self.assertEqual(machine_pin_client.machine_pin(),
                             machine_pin_client.NoAnswer("no answer from the build queue: it has no socket"))
            self.queue((0, wire.Refused("old code")))
            self.assertEqual(machine_pin_client.machine_pin(),
                             machine_pin_client.NoAnswer("the build queue refused the question: old code"))

    def test_an_answer_that_the_run_cannot_read_waits_for_nothing(self) -> None:
        self.queue((0, wire.Ok()))
        answer = machine_pin_client.machine_pin()
        assert isinstance(answer, machine_pin_client.NoAnswer)
        self.assertIn("cannot read", answer.reason)

    def check(self, words: Sequence[str], expected: tuple[int, str, str]) -> None:
        result = self.verify(*words)
        self.assertEqual((result.returncode, result.stdout, result.stderr), expected)

    def test_verify_keeps_the_permission_of_a_slow_queue(self) -> None:
        self.queue((SLOW_SECONDS, PIN))
        self.check(("--env", "SHOTS"), (0, "1\n0\nSHOTS=1\n", ""))

    def test_verify_says_no_answer_and_not_no_permission(self) -> None:
        self.limit(1)
        self.queue(SILENT, SILENT, (0, wire.MachinePin("")))
        self.check(("--env", "SHOTS"), (2, "", (
            "verify.sh: no answer from the build queue in 1 s. --env and --fetch need its answer about a machine permission. "
            "Start the run again.\n")))
        self.check((), (0, "0\n1\n\n",
                        "verify.sh: no answer from the build queue in 1 s. The run continues without saved results.\n"))
        self.limit(20)
        self.check(("--env", "SHOTS"), (2, "", f"verify.sh: {ENV_NEEDS_MAC_PIN}\n"))


if __name__ == "__main__":
    _ = unittest.main()
